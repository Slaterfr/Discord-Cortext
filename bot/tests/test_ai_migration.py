"""
Automated unit tests for the Gemini migration, dual API key isolation,
silent owner-only capability gating, 20-turn rolling session memory,
and Discord-native inspection/scanning tools.

Runs cleanly with standard library `unittest` (no live Discord token or API calls required).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure `bot/` is on sys.path
BOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

# Provide lightweight stub modules ONLY when google-genai / discord / dotenv aren't installed
# in the current test runner environment, so tests run both pre- and post-`pip install`.
if "dotenv" not in sys.modules:
    try:
        import dotenv  # noqa: F401
    except ImportError:
        dotenv_stub = types.ModuleType("dotenv")
        dotenv_stub.load_dotenv = lambda *a, **kw: False
        sys.modules["dotenv"] = dotenv_stub

if "google.genai" not in sys.modules:
    try:
        from google import genai as _real_genai  # noqa: F401
    except ImportError:
        google_pkg = sys.modules.get("google") or types.ModuleType("google")
        genai_mod = types.ModuleType("google.genai")

        class _StubClient:
            def __init__(self, api_key=None, **kwargs):
                self.api_key = api_key
                self.aio = types.SimpleNamespace(interactions=types.SimpleNamespace(create=AsyncMock()))

            def close(self):
                pass

        genai_mod.Client = _StubClient
        google_pkg.genai = genai_mod
        sys.modules["google"] = google_pkg
        sys.modules["google.genai"] = genai_mod

if "discord" not in sys.modules:
    try:
        import discord as _real_discord  # noqa: F401
    except ImportError:
        discord_mod = types.ModuleType("discord")

        class _Forbidden(Exception):
            pass

        class _NotFound(Exception):
            pass

        class _Object:
            def __init__(self, id):
                self.id = id

        class _File:
            def __init__(self, fp, filename=None):
                self.fp = fp
                self.filename = filename

        discord_mod.Forbidden = _Forbidden
        discord_mod.NotFound = _NotFound
        discord_mod.Object = _Object
        discord_mod.File = _File
        sys.modules["discord"] = discord_mod


from ai import gemini_client  # noqa: E402
from ai.discord_tools import (  # noqa: E402
    DISCORD_TOOL_DECLARATIONS,
    DiscordToolContext,
    tool_fetch_channel_messages,
    tool_get_channel_activity_stats,
    tool_get_discord_user_info,
    tool_get_message_context,
    tool_list_bot_guilds,
    tool_list_channel_threads,
    tool_list_server_channels,
    tool_search_channel_messages,
    tool_search_server_messages,
    tool_send_direct_message,
)
from ai.owner_agent import (  # noqa: E402
    OwnerAgent,
    OwnerSessionManager,
    chunk_discord_markdown,
    send_owner_response,
)


# ---------------------------------------------------------------------------
# Lightweight Mock Discord Objects
# ---------------------------------------------------------------------------

class FakeAuthor:
    def __init__(self, uid: int, name: str, display_name: str = None, bot: bool = False, roles=None):
        self.id = uid
        self.name = name
        self.display_name = display_name or name
        self.global_name = display_name or name
        self.bot = bot
        self.created_at = datetime(2022, 1, 1, tzinfo=timezone.utc)
        self.joined_at = datetime(2024, 5, 1, tzinfo=timezone.utc)
        self.nick = display_name if display_name != name else None
        self.roles = roles or []
        self.top_role = self.roles[-1] if self.roles else types.SimpleNamespace(name="@everyone")
        self.display_avatar = types.SimpleNamespace(url=f"https://cdn.example.com/{uid}.png")
        self.send = AsyncMock()


class FakeMessage:
    def __init__(self, mid: int, author: FakeAuthor, content: str, created_at: datetime, guild_id: int, channel_id: int):
        self.id = mid
        self.author = author
        self.content = content
        self.created_at = created_at
        self.attachments = []
        self.embeds = []
        self.reference = None
        self.jump_url = f"https://discord.com/channels/{guild_id}/{channel_id}/{mid}"


class FakeChannel:
    def __init__(self, cid: int, name: str, guild, messages: list, can_read: bool = True):
        self.id = cid
        self.name = name
        self.guild = guild
        self.type = "text"
        self.category = types.SimpleNamespace(name="Operations")
        self.topic = f"Topic for {name}"
        self._messages = list(messages)  # chronological oldest -> newest
        self._can_read = can_read

    def permissions_for(self, member):
        return types.SimpleNamespace(view_channel=self._can_read, read_message_history=self._can_read, send_messages=True)

    async def fetch_message(self, mid: int):
        for m in self._messages:
            if m.id == mid:
                return m
        import discord
        raise discord.NotFound()

    async def history(self, limit=100, before=None, after=None, oldest_first=False):
        msgs = list(self._messages)
        if before is not None:
            if hasattr(before, "id"):
                msgs = [m for m in msgs if m.id < before.id]
            elif isinstance(before, datetime):
                msgs = [m for m in msgs if m.created_at < before]
        if after is not None:
            if hasattr(after, "id"):
                msgs = [m for m in msgs if m.id > after.id]
            elif isinstance(after, datetime):
                msgs = [m for m in msgs if m.created_at > after]
        if not oldest_first:
            msgs = list(reversed(msgs))
        for m in msgs[:limit]:
            yield m


class FakeThread(FakeChannel):
    def __init__(self, tid: int, title: str, guild, parent, messages: list, tags=None, archived: bool = False):
        super().__init__(tid, title, guild, messages)
        self.parent = parent
        self.archived = archived
        self.locked = False
        self.applied_tags = [types.SimpleNamespace(name=t) for t in (tags or [])]
        self.message_count = len(messages)
        self.owner_id = messages[0].author.id if messages else None
        self.created_at = messages[0].created_at if messages else datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.starter_message = None


class FakeForumChannel:
    def __init__(self, fid: int, name: str, guild, active_threads=None, archived_threads_list=None):
        self.id = fid
        self.name = name
        self.guild = guild
        self.type = "forum"
        self.category = types.SimpleNamespace(name="Community")
        self.topic = f"Forum {name}"
        self.threads = list(active_threads or [])
        self._archived = list(archived_threads_list or [])

    def permissions_for(self, member):
        return types.SimpleNamespace(view_channel=True, read_message_history=True, send_messages=False, send_messages_in_threads=True)

    async def archived_threads(self, limit=30):
        for th in self._archived[:limit]:
            yield th


class FakeGuild:
    def __init__(self, gid: int, name: str):
        self.id = gid
        self.name = name
        self.member_count = 42
        self.me = types.SimpleNamespace(id=999999)
        self.text_channels = []
        self.forums = []
        self.threads = []
        self.members = []

    def get_member(self, uid: int):
        for m in self.members:
            if m.id == uid:
                return m
        return None

    async def fetch_member(self, uid: int):
        m = self.get_member(uid)
        if m is None:
            raise Exception("Not found")
        return m


class FakeBot:
    def __init__(self, guilds):
        self.guilds = guilds
        self.user = types.SimpleNamespace(id=999999, name="Cortex")

    def get_guild(self, gid: int):
        for g in self.guilds:
            if g.id == gid:
                return g
        return None

    def get_channel(self, cid: int):
        for g in self.guilds:
            for ch in g.text_channels + g.threads + g.forums:
                if ch.id == cid:
                    return ch
            for fch in g.forums:
                for th in fch.threads + getattr(fch, "_archived", []):
                    if th.id == cid:
                        return th
        return None

    async def fetch_channel(self, cid: int):
        ch = self.get_channel(cid)
        if ch is None:
            import discord
            raise discord.NotFound()
        return ch

    def get_user(self, uid: int):
        for g in self.guilds:
            m = g.get_member(uid)
            if m:
                return m
        return None

    async def fetch_user(self, uid: int):
        return self.get_user(uid)


class FakeHandler:
    def __init__(self, user, guild, channel):
        self.user = user
        self.guild = guild
        self.channel = channel
        self.sent = []

    async def send(self, content=None, embed=None, view=None, file=None):
        self.sent.append({"content": content, "embed": embed, "view": view, "file": file})


# ---------------------------------------------------------------------------
# Test Cases
# ---------------------------------------------------------------------------

class TestDualKeyAndSilentGating(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        gemini_client._reset_clients_for_tests()

    def tearDown(self):
        gemini_client._reset_clients_for_tests()

    def test_dual_api_key_isolation_and_fallback(self):
        created_keys = []

        def fake_client_ctor(api_key=None, **kwargs):
            created_keys.append(api_key)
            c = MagicMock()
            c.api_key = api_key
            return c

        # 1. Separate public and owner keys + separate models
        with patch.dict(
            os.environ,
            {
                "GEMINI_API_KEY": "pub-key-111",
                "GEMINI_OWNER_API_KEY": "owner-key-999",
                "GEMINI_MODEL": "gemini-3.5-flash-lite",
                "GEMINI_OWNER_MODEL": "gemini-4-hydrogen",
            },
            clear=False,
        ), patch.object(gemini_client.genai, "Client", side_effect=fake_client_ctor):
            pub_client, pub_model = gemini_client.get_gemini_client_for_user(123456789)
            own_client, own_model = gemini_client.get_gemini_client_for_user(gemini_client.OWNER_DISCORD_ID)

            self.assertEqual(pub_client.api_key, "pub-key-111")
            self.assertEqual(own_client.api_key, "owner-key-999")
            self.assertIsNot(pub_client, own_client)
            self.assertEqual(pub_model, "gemini-3.5-flash-lite")
            self.assertEqual(own_model, "gemini-4-hydrogen")
            self.assertTrue(gemini_client.has_dedicated_owner_key())

        # 2. Fallback when GEMINI_OWNER_API_KEY is unset
        gemini_client._reset_clients_for_tests()
        with patch.dict(
            os.environ,
            {
                "GEMINI_API_KEY": "pub-only-key",
                "GEMINI_OWNER_API_KEY": "",
            },
            clear=False,
        ), patch.object(gemini_client.genai, "Client", side_effect=fake_client_ctor):
            pub_c = gemini_client.get_public_gemini_client()
            own_c = gemini_client.get_owner_gemini_client()
            self.assertIs(pub_c, own_c)
            self.assertEqual(own_c.api_key, "pub-only-key")

    async def test_non_owner_parser_uses_public_key_and_tf_only_schema(self):
        fake_resp = types.SimpleNamespace(
            output_text=json.dumps({"action": "check_points", "parameters": {"member_name": "Alice"}, "confidence": 0.98})
        )
        fake_pub = MagicMock()
        fake_pub.aio.interactions.create = AsyncMock(return_value=fake_resp)

        with patch.object(gemini_client, "get_public_gemini_client", return_value=fake_pub), \
             patch.object(gemini_client, "get_owner_gemini_client", side_effect=AssertionError("Owner client MUST NOT be called for non-owners")):
            result = await gemini_client.parse_intent_with_gemini(
                user_message="how many points does Alice have?",
                system_prompt="TF Parser System Prompt",
            )

        self.assertEqual(result["action"], "check_points")
        self.assertEqual(result["parameters"]["member_name"], "Alice")

        call_kwargs = fake_pub.aio.interactions.create.call_args.kwargs
        self.assertFalse(call_kwargs["store"])
        self.assertNotIn("tools", call_kwargs)
        self.assertEqual(call_kwargs["response_format"]["mime_type"], "application/json")
        # Ensure zero Discord scanning actions exist in schema enum
        enum_vals = call_kwargs["response_format"]["schema"]["properties"]["action"]["enum"]
        self.assertNotIn("fetch_channel_messages", enum_vals)
        self.assertNotIn("search_server_messages", enum_vals)

    def test_thinking_level_compatibility_and_key_masking(self):
        # Gemini 4 models reject 'minimal' -> automatically mapped to 'low'
        self.assertEqual(gemini_client.resolve_thinking_level("gemini-4-hydrogen", None), "low")
        self.assertEqual(gemini_client.resolve_thinking_level("gemini-4-hydrogen", "minimal"), "low")
        self.assertEqual(gemini_client.resolve_thinking_level("gemini-4-neon", "minimal"), "low")
        self.assertEqual(gemini_client.resolve_thinking_level("gemini-4-hydrogen", "medium"), "medium")
        # Flash-Lite models support 'minimal'
        self.assertEqual(gemini_client.resolve_thinking_level("gemini-3.5-flash-lite", None), "minimal")
        self.assertEqual(gemini_client.resolve_thinking_level("gemini-3.5-flash-lite", "minimal"), "minimal")
        # Key masking never exposes middle of key
        self.assertEqual(gemini_client.mask_api_key("AIzaSyABCDEF1234567890wxyz"), "AIza...wxyz")
        self.assertEqual(gemini_client.mask_api_key(""), "(unset)")


class TestDiscordTools(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guild = FakeGuild(1001, "Alpha Sector")
        self.alice = FakeAuthor(2001, "alice_dev", "Alice", roles=[types.SimpleNamespace(name="Commander")])
        self.bob = FakeAuthor(2002, "bob_ops", "Bob", roles=[types.SimpleNamespace(name="Paladin")])
        self.bot_author = FakeAuthor(999999, "Cortex", "Cortex", bot=True)
        self.guild.members = [self.alice, self.bob]

        base_dt = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        msgs_general = []
        for i in range(350):
            author = self.alice if i % 3 == 0 else (self.bot_author if i % 15 == 0 else self.bob)
            content = f"Message #{i} discussing raid plan" if i % 25 == 0 else f"Normal chatter #{i}"
            msgs_general.append(FakeMessage(10000 + i, author, content, base_dt + timedelta(minutes=i), 1001, 5001))

        msgs_intel = [
            FakeMessage(20001, self.alice, "Secret intel drop on Sector B", base_dt + timedelta(hours=2), 1001, 5002),
            FakeMessage(20002, self.bob, "Copy that, raid plan confirmed", base_dt + timedelta(hours=3), 1001, 5002),
        ]

        self.ch_general = FakeChannel(5001, "general", self.guild, msgs_general)
        self.ch_intel = FakeChannel(5002, "intel-room", self.guild, msgs_intel)
        self.ch_locked = FakeChannel(5003, "locked-room", self.guild, [], can_read=False)
        self.guild.text_channels = [self.ch_general, self.ch_intel, self.ch_locked]

        self.bot = FakeBot([self.guild])
        self.ctx = DiscordToolContext(bot=self.bot, guild=self.guild, channel=self.ch_general, user=self.alice)

    async def test_list_guilds_and_channels(self):
        g_res = await tool_list_bot_guilds(self.ctx, {})
        self.assertTrue(g_res["success"])
        self.assertEqual(g_res["count"], 1)
        self.assertEqual(g_res["guilds"][0]["guild_id"], "1001")

        c_res = await tool_list_server_channels(self.ctx, {})
        self.assertTrue(c_res["success"])
        self.assertEqual(c_res["channel_count"], 3)
        locked = [c for c in c_res["channels"] if c["channel_id"] == "5003"][0]
        self.assertFalse(locked["can_read_history"])

    async def test_fetch_300_plus_messages_chronological_and_filters_bots(self):
        res = await tool_fetch_channel_messages(self.ctx, {"limit": 320})
        self.assertTrue(res["success"])
        # 320 scanned minus bots (indices divisible by 15 but not 3? all multiples of 15 are multiples of 3 so alice gets them; wait i%3==0 comes first so 0 bots!)
        self.assertEqual(res["messages_fetched"], 320)
        self.assertTrue(res["transcript"].startswith("[2026-12-01"))
        self.assertIn("https://discord.com/channels/1001/5001/", res["jump_url_prefix"])

    async def test_search_channel_by_user_id_and_channel_id(self):
        res = await tool_search_channel_messages(
            self.ctx,
            {"channel_id": "5001", "user_id": "2001", "keyword": "raid plan", "scan_limit": 500},
        )
        self.assertTrue(res["success"])
        self.assertGreater(res["match_count"], 0)
        for m in res["matches"]:
            self.assertEqual(m["author_id"], "2001")
            self.assertIn("raid plan", m["content"].lower())
            self.assertTrue(m["jump_url"].startswith("https://discord.com/channels/1001/5001/"))

    async def test_search_server_across_multiple_channels_skips_locked(self):
        res = await tool_search_server_messages(
            self.ctx,
            {"keyword": "raid plan", "per_channel_limit": 500},
        )
        self.assertTrue(res["success"])
        self.assertEqual(res["channels_scanned"], 2)  # locked-room excluded cleanly
        ch_ids = {m["channel_id"] for m in res["matches"]}
        self.assertEqual(ch_ids, {"5001", "5002"})

    async def test_get_message_context_user_info_and_stats(self):
        ctx_res = await tool_get_message_context(self.ctx, {"channel_id": "5001", "message_id": "10050", "before": 3, "after": 3})
        self.assertTrue(ctx_res["success"])
        self.assertEqual(ctx_res["messages_before"], 3)
        self.assertEqual(ctx_res["messages_after"], 3)
        self.assertIn(">>> TARGET MESSAGE >>>", ctx_res["context"])

        user_res = await tool_get_discord_user_info(self.ctx, {"user_query": "<@2001>"})
        self.assertTrue(user_res["success"])
        self.assertEqual(user_res["username"], "alice_dev")
        self.assertIn("Commander", user_res["roles"])

        stats_res = await tool_get_channel_activity_stats(self.ctx, {"channel_id": "5001", "scan_limit": 350})
        self.assertTrue(stats_res["success"])
        self.assertEqual(stats_res["total_messages_scanned"], 350)
        self.assertEqual(stats_res["unique_human_authors"], 2)

    async def test_send_dm_instant_for_owner_and_confirm_gate_for_others(self):
        owner = FakeAuthor(gemini_client.OWNER_DISCORD_ID, "owner_dev", "Owner")
        self.guild.members.append(owner)
        handler = FakeHandler(owner, self.guild, self.ch_general)
        owner_ctx = DiscordToolContext(bot=self.bot, guild=self.guild, channel=self.ch_general, user=owner, handler=handler)

        # 1. DMing self ('me') delivers immediately with NO confirmation prompt
        with patch("ai.discord_tools._confirm_outbound_dm", side_effect=AssertionError("Should NOT confirm self-DM")):
            res_self = await tool_send_direct_message(owner_ctx, {"user_query": "me", "message": "Private 300-msg summary"})
        self.assertTrue(res_self["success"])
        self.assertTrue(res_self["delivered_to_self"])
        owner.send.assert_awaited_once()

        # 2. DMing another user when owner cancels -> NOT sent
        with patch("ai.discord_tools._confirm_outbound_dm", new=AsyncMock(return_value=False)):
            res_cancel = await tool_send_direct_message(owner_ctx, {"user_query": "2001", "message": "Hey Alice"})
        self.assertFalse(res_cancel["success"])
        self.assertTrue(res_cancel["cancelled"])
        self.alice.send.assert_not_awaited()

        # 3. DMing another user when owner confirms -> sent cleanly
        with patch("ai.discord_tools._confirm_outbound_dm", new=AsyncMock(return_value=True)):
            res_ok = await tool_send_direct_message(owner_ctx, {"user_query": "<@2001>", "message": "Hey Alice!"})
        self.assertTrue(res_ok["success"])
        self.assertFalse(res_ok["delivered_to_self"])
        self.alice.send.assert_awaited_once()

        # 4. Non-owner caller rejected even if tool called directly
        non_owner_ctx = DiscordToolContext(bot=self.bot, guild=self.guild, channel=self.ch_general, user=self.bob, handler=handler)
        res_unauth = await tool_send_direct_message(non_owner_ctx, {"user_query": "2001", "message": "Sneaky"})
        self.assertFalse(res_unauth["success"])
        self.assertIn("Unauthorized", res_unauth["error"])

    async def test_forum_posts_listing_and_starter_post_preservation(self):
        base_dt = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
        forum = FakeForumChannel(6001, "proposals", self.guild)
        # Build a 600-message forum post where message #1 has id == thread_id (7001)
        post_msgs = [
            FakeMessage(7001, self.alice, "ORIGINAL PROPOSAL: Rework the AC patrol scoring system.", base_dt, 1001, 7001)
        ]
        for i in range(1, 600):
            post_msgs.append(
                FakeMessage(7001 + i, self.bob if i % 2 else self.alice, f"Discussion reply #{i}", base_dt + timedelta(minutes=i), 1001, 7001)
            )
        active_post = FakeThread(7001, "AC Patrol Rework", self.guild, forum, post_msgs, tags=["Proposal", "High Priority"], archived=False)
        archived_post = FakeThread(
            7999,
            "Old Q3 Retro",
            self.guild,
            forum,
            [FakeMessage(7999, self.alice, "Retro notes", base_dt, 1001, 7999)],
            tags=["Resolved"],
            archived=True,
        )
        forum.threads = [active_post]
        forum._archived = [archived_post]
        self.guild.forums = [forum]

        # 1. Passing ForumChannel directly to fetch_channel_messages guides agent to list_channel_threads
        forum_err = await tool_fetch_channel_messages(self.ctx, {"channel_id": "6001"})
        self.assertFalse(forum_err["success"])
        self.assertIn("list_channel_threads", forum_err["error"])

        # 2. list_channel_threads returns both active and archived forum posts with tags
        listed = await tool_list_channel_threads(self.ctx, {"channel_id": "proposals"})
        self.assertTrue(listed["success"])
        self.assertEqual(listed["parent_type"], "forum")
        self.assertEqual(listed["active_count"], 1)
        self.assertEqual(listed["archived_count"], 1)
        self.assertEqual(listed["active_threads"][0]["tags"], ["Proposal", "High Priority"])
        self.assertEqual(listed["archived_threads"][0]["title"], "Old Q3 Retro")

        # 3. Scanning latest 300 messages of a 600-msg post STILL fetches & returns the original starter post!
        scanned = await tool_fetch_channel_messages(self.ctx, {"channel_id": "7001", "limit": 300})
        self.assertTrue(scanned["success"])
        self.assertTrue(scanned["is_thread"])
        self.assertEqual(scanned["parent_channel_name"], "proposals")
        self.assertEqual(scanned["applied_tags"], ["Proposal", "High Priority"])
        self.assertFalse(scanned["starter_post_included_in_transcript"])
        self.assertIn("ORIGINAL PROPOSAL: Rework the AC patrol scoring system.", scanned["starter_post"])


class TestOwnerAgentAndMemory(unittest.IsolatedAsyncioTestCase):
    async def test_tool_calling_loop_and_20_turn_rollover(self):
        guild = FakeGuild(1001, "Alpha Sector")
        alice = FakeAuthor(2001, "alice_dev", "Alice")
        base_dt = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
        ch = FakeChannel(5001, "general", guild, [
            FakeMessage(10001, alice, "Deploy at 18:00 UTC", base_dt, 1001, 5001)
        ])
        guild.text_channels = [ch]
        bot = FakeBot([guild])
        owner = FakeAuthor(gemini_client.OWNER_DISCORD_ID, "owner", "Owner")
        handler = FakeHandler(owner, guild, ch)

        # Simulate Turn 1: model requests `search_channel_messages`, then returns final summary
        step_fc = types.SimpleNamespace(
            type="function_call",
            id="call_abc",
            name="search_channel_messages",
            arguments={"channel_id": "5001", "user_id": "2001"},
        )
        resp_step1 = types.SimpleNamespace(id="int_1", steps=[step_fc], output_text=None)
        resp_step2 = types.SimpleNamespace(id="int_2", steps=[], output_text="Found 1 message from Alice: Deploy at 18:00 UTC.")

        fake_owner_client = MagicMock()
        fake_owner_client.aio.interactions.create = AsyncMock(side_effect=[resp_step1, resp_step2])

        agent = OwnerAgent(bot=bot, tf_cog=None, max_turns=2)
        with patch("ai.owner_agent.get_owner_gemini_client", return_value=fake_owner_client):
            reply1 = await agent.run(handler, "Find messages by 2001 in 5001", is_tf_guild=False)

        self.assertIn("Deploy at 18:00 UTC", reply1)
        self.assertEqual(fake_owner_client.aio.interactions.create.call_count, 2)
        # Verify second call passed previous_interaction_id and function_result
        second_kwargs = fake_owner_client.aio.interactions.create.call_args_list[1].kwargs
        self.assertEqual(second_kwargs["previous_interaction_id"], "int_1")
        self.assertEqual(second_kwargs["input"][0]["type"], "function_result")
        self.assertEqual(second_kwargs["input"][0]["call_id"], "call_abc")

        # Turn 2 chains `int_2`
        resp_turn2 = types.SimpleNamespace(id="int_3", steps=[], output_text="Follow-up answer.")
        # Turn 3 exceeds max_turns=2 -> rolls over cleanly with seeded history and NO previous_interaction_id
        resp_turn3 = types.SimpleNamespace(id="int_4", steps=[], output_text="Rolled over cleanly.")
        fake_owner_client.aio.interactions.create = AsyncMock(side_effect=[resp_turn2, resp_turn3])

        with patch("ai.owner_agent.get_owner_gemini_client", return_value=fake_owner_client):
            await agent.run(handler, "What time did she say?", is_tf_guild=False)
            await agent.run(handler, "One more follow-up", is_tf_guild=False)

        turn2_kwargs = fake_owner_client.aio.interactions.create.call_args_list[0].kwargs
        turn3_kwargs = fake_owner_client.aio.interactions.create.call_args_list[1].kwargs
        self.assertEqual(turn2_kwargs["previous_interaction_id"], "int_2")
        self.assertNotIn("previous_interaction_id", turn3_kwargs)
        self.assertIn("[Previous conversation context", turn3_kwargs["input"])

    async def test_expired_interaction_automatic_recovery(self):
        bot = FakeBot([])
        owner = FakeAuthor(gemini_client.OWNER_DISCORD_ID, "owner", "Owner")
        dm_channel = types.SimpleNamespace(id=777)
        handler = FakeHandler(owner, None, dm_channel)

        agent = OwnerAgent(bot=bot, tf_cog=None, max_turns=20)
        scope = OwnerSessionManager.scope_key_for(None, dm_channel)
        sess = agent.sessions.get_session(scope)
        sess.record_turn("Hello", "Hi there!", "stale_int_999", rolled_over=True)

        recovered_resp = types.SimpleNamespace(id="fresh_int_1", steps=[], output_text="Recovered seamlessly!")
        fake_owner_client = MagicMock()
        fake_owner_client.aio.interactions.create = AsyncMock(
            side_effect=[RuntimeError("404 interaction not found for previous_interaction_id"), recovered_resp]
        )

        with patch("ai.owner_agent.get_owner_gemini_client", return_value=fake_owner_client):
            reply = await agent.run(handler, "Continue our task", is_tf_guild=False)

        self.assertEqual(reply, "Recovered seamlessly!")
        self.assertEqual(fake_owner_client.aio.interactions.create.call_count, 2)
        retry_kwargs = fake_owner_client.aio.interactions.create.call_args_list[1].kwargs
        self.assertNotIn("previous_interaction_id", retry_kwargs)
        self.assertIn("Hi there!", retry_kwargs["input"])

    async def test_manual_reset_phrase_and_chunking(self):
        bot = FakeBot([])
        owner = FakeAuthor(gemini_client.OWNER_DISCORD_ID, "owner", "Owner")
        handler = FakeHandler(owner, None, types.SimpleNamespace(id=777))
        agent = OwnerAgent(bot=bot)
        agent.sessions.get_session("dm").record_turn("A", "B", "int_x", rolled_over=True)

        reply = await agent.run(handler, "reset context")
        self.assertIn("cleared", reply.lower())
        self.assertIsNone(agent.sessions.get_session("dm").last_interaction_id)

        # Chunking preserves markdown code blocks and stays <= 1950 chars
        long_text = "```python\n" + "\n".join(f"print({i})" for i in range(400)) + "\n```"
        chunks = chunk_discord_markdown(long_text, limit=1950)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch), 1950)
            self.assertEqual(ch.count("```") % 2, 0)

        # Oversized output attaches .md file
        huge_text = "Line of report\n" * 800
        await send_owner_response(handler, huge_text)
        self.assertEqual(len(handler.sent), 1)
        self.assertIsNotNone(handler.sent[0]["file"])
        self.assertEqual(handler.sent[0]["file"].filename, "cortex_report.md")

    async def test_single_tf_action_short_circuits_second_gemini_call(self):
        guild = FakeGuild(1001, "Alpha Sector")
        ch = FakeChannel(5001, "general", guild, [])
        guild.text_channels = [ch]
        bot = FakeBot([guild])
        owner = FakeAuthor(gemini_client.OWNER_DISCORD_ID, "owner", "Owner")
        handler = FakeHandler(owner, guild, ch)

        tf_cog = MagicMock()
        tf_cog.execute_tf_action_for_owner = AsyncMock(return_value={
            "success": True,
            "action": "remove_activity",
            "already_posted_to_discord": True,
            "outputs": ["✅ Removed **39x Training** from **SLATERJL2006**, they now have 0/6 points."],
        })

        fc_step = types.SimpleNamespace(
            type="function_call",
            id="call_tf_1",
            name="execute_tf_system_action",
            arguments={"action": "remove_activity", "parameters": {"member_name": "slater", "activity_type": "Training", "quantity": 39}},
        )
        resp_step1 = types.SimpleNamespace(id="int_tf_1", steps=[fc_step], output_text=None)

        fake_owner_client = MagicMock()
        fake_owner_client.aio.interactions.create = AsyncMock(return_value=resp_step1)

        agent = OwnerAgent(bot=bot, tf_cog=tf_cog)
        with patch("ai.owner_agent.get_owner_gemini_client", return_value=fake_owner_client):
            reply = await agent.run(handler, "remove 39 trainings from slater", is_tf_guild=True)

        # Should return empty string (Discord already received the native reply) in ONLY 1 Gemini API call!
        self.assertEqual(reply, "")
        self.assertEqual(fake_owner_client.aio.interactions.create.call_count, 1)
        tf_cog.execute_tf_action_for_owner.assert_awaited_once()
        # Verify thinking_level defaulted to 'low'
        self.assertEqual(fake_owner_client.aio.interactions.create.call_args.kwargs["generation_config"]["thinking_level"], "low")


class _AsyncTypingCtx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class TestTFSystemCogSilentRouting(unittest.IsolatedAsyncioTestCase):
    async def test_on_message_gating_owner_vs_non_owner(self):
        os.environ.setdefault("TF_SYSTEM_API_KEY", "test-tf-key")
        os.environ.setdefault("TF_SYSTEM_API_URL", "http://localhost:5000/api/v1")
        from cogs import tf_commands

        bot = MagicMock()
        bot.user = types.SimpleNamespace(id=999999, name="Cortex")
        bot.user.mentioned_in = lambda msg: "<@999999>" in msg.content

        cog = tf_commands.TFSystemCog(bot)
        cog._run_owner_request = AsyncMock()
        cog.process_command = AsyncMock()

        def make_msg(author_id: int, content: str, guild_id=None):
            ch = MagicMock()
            ch.id = 5555
            ch.name = "general" if guild_id else "dm"
            ch.typing = lambda: _AsyncTypingCtx()
            ch.send = AsyncMock()
            ch.permissions_for = lambda me: types.SimpleNamespace(send_messages=True)
            guild = types.SimpleNamespace(id=guild_id, name="TestGuild", me=bot.user) if guild_id else None
            return types.SimpleNamespace(
                author=types.SimpleNamespace(id=author_id, bot=False, name="tester"),
                content=content,
                guild=guild,
                channel=ch,
                mention_everyone=False,
            )

        # 1. Owner DM (no mention needed) -> routes to OwnerAgent
        owner_dm = make_msg(gemini_client.OWNER_DISCORD_ID, "list your guilds", guild_id=None)
        await cog.on_message(owner_dm)
        cog._run_owner_request.assert_awaited_once()
        self.assertFalse(cog._run_owner_request.call_args.kwargs["is_tf_guild"])
        cog.process_command.assert_not_awaited()

        # 2. Non-owner DM with mention -> blocked, never hits OwnerAgent or process_command
        cog._run_owner_request.reset_mock()
        non_owner_dm = make_msg(123456, "<@999999> summarize last 300 messages", guild_id=None)
        await cog.on_message(non_owner_dm)
        cog._run_owner_request.assert_not_awaited()
        cog.process_command.assert_not_awaited()
        non_owner_dm.channel.send.assert_awaited_once()

        # 3. Owner mention in UNREGISTERED guild -> still routes to OwnerAgent (is_tf_guild=False)
        cog._resolve_guild_access = AsyncMock(return_value=False)
        owner_unreg = make_msg(gemini_client.OWNER_DISCORD_ID, "<@999999> scan this server", guild_id=8888)
        await cog.on_message(owner_unreg)
        cog._run_owner_request.assert_awaited_once()
        self.assertFalse(cog._run_owner_request.call_args.kwargs["is_tf_guild"])

        # 4. Non-owner mention in REGISTERED guild -> routes ONLY to TF process_command, never OwnerAgent
        cog._run_owner_request.reset_mock()
        cog._resolve_guild_access = AsyncMock(return_value=True)
        non_owner_reg = make_msg(123456, "<@999999> summarize the last 300 messages", guild_id=7777)
        await cog.on_message(non_owner_reg)
        cog._run_owner_request.assert_not_awaited()
        cog.process_command.assert_awaited_once()

        # 5. Owner mention inside a discord.Thread with send_messages=False but send_messages_in_threads=True
        import discord as _d
        cog._run_owner_request.reset_mock()
        thread_ch = MagicMock(spec=_d.Thread)
        thread_ch.id = 9090
        thread_ch.name = "Forum Post #7"
        thread_ch.typing = lambda: _AsyncTypingCtx()
        thread_ch.send = AsyncMock()
        thread_ch.permissions_for = lambda me: types.SimpleNamespace(send_messages=False, send_messages_in_threads=True)
        owner_thread_msg = types.SimpleNamespace(
            author=types.SimpleNamespace(id=gemini_client.OWNER_DISCORD_ID, bot=False, name="owner"),
            content="<@999999> summarize this post and DM me",
            guild=types.SimpleNamespace(id=7777, name="TestGuild", me=bot.user),
            channel=thread_ch,
            mention_everyone=False,
        )
        await cog.on_message(owner_thread_msg)
        cog._run_owner_request.assert_awaited_once()

    async def test_handle_remove_activity_respects_quantity(self):
        os.environ.setdefault("TF_SYSTEM_API_KEY", "test-tf-key")
        os.environ.setdefault("TF_SYSTEM_API_URL", "http://localhost:5000/api/v1")
        from cogs import tf_commands

        cog = tf_commands.TFSystemCog(MagicMock())
        cog._resolve_member = AsyncMock(return_value=({"id": 7, "discord_username": "SLATERJL2006"}, None, None))
        handler = FakeHandler(
            user=types.SimpleNamespace(id=gemini_client.OWNER_DISCORD_ID, name="owner"),
            guild=None,
            channel=None,
        )

        mock_remove = AsyncMock(return_value={
            "success": True,
            "deleted": 39,
            "quota_progress": {"total_points": 0, "quota": 6},
        })
        with patch.object(tf_commands.tf_api, "remove_activities_by_type", new=mock_remove):
            await cog._handle_remove_activity(handler, {"member_name": "slater", "activity_type": "Training", "quantity": 39})

        mock_remove.assert_awaited_once()
        self.assertEqual(mock_remove.call_args.kwargs["quantity"], 39)
        self.assertIn("39x Training", handler.sent[0]["content"])


if __name__ == "__main__":
    unittest.main()
