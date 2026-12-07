"""
TF System API Client for Discord Bot
This module provides an easy-to-use Python client for interacting with TF_System API from your Discord bot."""

import aiohttp
import os
from contextvars import ContextVar
from typing import Optional, Dict, List
from datetime import datetime

# Task-isolated Discord Guild ID so concurrent commands from multiple guilds never race
_current_guild_id: ContextVar[Optional[str]] = ContextVar("tf_api_guild_id", default=None)


class TFSystemAPI:
    """
    Client for interacting with TF System API
    
    Usage:
        api = TFSystemAPI(
            api_url="https://your-tf-system.onrender.com/api/v1",
            api_key="your-api-key-here"
        )
        
        # Get all members
        members = await api.get_members()
        
        # Change rank
        result = await api.change_member_rank(
            member_id=1,
            new_rank="Commander",
            discord_user_id=str(ctx.author.id)
        )
    """
    
    def __init__(self, api_url: str = None, api_key: str = None, group_id: Optional[int] = None, roblox_group_id: Optional[str] = None, discord_group_id: Optional[str] = None):
        """
        Initialize the API client
        
        Args:
            api_url: Base URL of the TF System API (e.g., https://your-app.onrender.com/api/v1)
            api_key: API key for authentication
            group_id: Optional system group ID for multi-tenant routing (defaults to 1)
            roblox_group_id: Optional Roblox group ID for multi-tenant routing
            discord_group_id: Optional Discord Guild ID for multi-tenant routing
        """
        self.api_url = api_url or os.getenv('TF_SYSTEM_API_URL', 'http://localhost:5000/api/v1')
        self.api_key = api_key or os.getenv('TF_SYSTEM_API_KEY', '')
        
        if not self.api_key:
            raise ValueError("API key must be provided or set in TF_SYSTEM_API_KEY environment variable")
        
        self.group_id = group_id or (int(os.getenv('TF_SYSTEM_GROUP_ID')) if os.getenv('TF_SYSTEM_GROUP_ID') else None)
        self.roblox_group_id = roblox_group_id or os.getenv('TF_ROBLOX_GROUP_ID')
        self.discord_group_id = discord_group_id or os.getenv('TF_DISCORD_GROUP_ID')

        self.headers = {
            'Authorization': f'Bearer {self.api_key}',
            'Content-Type': 'application/json'
        }

        if self.group_id:
            self.headers['X-Group-ID'] = str(self.group_id)
        elif self.roblox_group_id:
            self.headers['X-Roblox-Group-ID'] = str(self.roblox_group_id)
        elif self.discord_group_id:
            self.headers['X-Discord-Group-ID'] = str(self.discord_group_id)

        # Per-tenant in-memory TTL caches (keyed by guild/tenant scope)
        self._activity_types_cache: Dict[str, Dict] = {}
        self._quotas_cache: Dict[str, Dict] = {}
        self._ranks_cache: Dict[str, Dict] = {}
        self._group_cache: Dict[str, Dict] = {}
        self._cache_ttl = 300  # 5 minutes
        self._session: Optional[aiohttp.ClientSession] = None

    def bind_guild(self, discord_group_id: Optional[str]):
        """Bind Discord Guild ID to the current async task (race-free across concurrent guilds)."""
        _current_guild_id.set(str(discord_group_id) if discord_group_id else None)

    def set_tenant(self, group_id: Optional[int] = None, roblox_group_id: Optional[str] = None, discord_group_id: Optional[str] = None):
        """
        Backwards-compatible tenant binder.
        When discord_group_id is passed, binds strictly to the current async task via ContextVar
        instead of mutating global headers (preventing cross-guild race conditions).
        """
        if discord_group_id:
            self.bind_guild(str(discord_group_id))
            return
        if group_id:
            self.group_id = group_id
            self.headers['X-Group-ID'] = str(group_id)
            self.headers.pop('X-Roblox-Group-ID', None)
            self.headers.pop('X-Discord-Group-ID', None)
        elif roblox_group_id:
            self.roblox_group_id = str(roblox_group_id)
            self.headers['X-Roblox-Group-ID'] = str(roblox_group_id)
            self.headers.pop('X-Group-ID', None)
            self.headers.pop('X-Discord-Group-ID', None)

    def _effective_cache_key(self, guild_id: Optional[str] = None) -> str:
        eff_guild = guild_id or _current_guild_id.get()
        if eff_guild:
            return f"guild:{eff_guild}"
        if self.group_id:
            return f"group:{self.group_id}"
        if self.roblox_group_id:
            return f"roblox:{self.roblox_group_id}"
        if self.discord_group_id:
            return f"guild:{self.discord_group_id}"
        return "default"

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=15)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _request(self, method: str, endpoint: str, **kwargs) -> Dict:
        """Make an HTTP request to the API with task-isolated or explicit guild_id multi-tenant routing."""
        url = f"{self.api_url}{endpoint}"

        req_headers = self.headers.copy()
        guild_id = kwargs.pop('guild_id', None) or _current_guild_id.get()
        if guild_id:
            # Ensure X-Discord-Group-ID takes precedence over any default X-Group-ID / X-Roblox-Group-ID
            req_headers.pop('X-Group-ID', None)
            req_headers.pop('X-Roblox-Group-ID', None)
            req_headers['X-Discord-Group-ID'] = str(guild_id)
        if 'headers' in kwargs:
            req_headers.update(kwargs.pop('headers'))

        session = await self._get_session()
        try:
            async with session.request(method, url, headers=req_headers, **kwargs) as response:
                try:
                    data = await response.json(content_type=None)
                except Exception:
                    raw_text = await response.text()
                    return {
                        'success': False,
                        'error': f'http_{response.status}',
                        'message': f'Backend returned non-JSON response (HTTP {response.status}): {raw_text[:200]}',
                    }

                if not isinstance(data, dict):
                    data = {'data': data}

                # Check for rate limiting
                if response.status == 429:
                    return {
                        'success': False,
                        'error': 'rate_limit',
                        'message': 'Rate limit exceeded. Please wait a moment and try again.',
                        **data
                    }

                return data
        except aiohttp.ClientError as e:
            return {
                'success': False,
                'error': 'connection_error',
                'message': f'Failed to connect to TF System: {str(e)}'
            }
        except Exception as e:
            return {
                'success': False,
                'error': 'unknown_error',
                'message': f'Unexpected error: {str(e)}'
            }
    
    # ========================================
    # SYSTEM STATUS
    # ========================================
    
    async def get_status(self, guild_id: Optional[str] = None) -> Dict:
        """
        Get system status
        
        Args:
            guild_id: Optional Discord guild/server ID for multi-tenant routing
            
        Returns:
            dict: System status information
        """
        return await self._request('GET', '/status', guild_id=guild_id)
    
    async def verify_auth(self) -> Dict:
        """
        Verify API authentication
        
        Returns:
            dict: Authentication verification result
        """
        return await self._request('POST', '/auth/verify')
    
    # ========================================
    # MEMBER MANAGEMENT
    # ========================================
    
    async def get_members(self, search: str = None, rank: str = None, limit: int = 100) -> Dict:
        """
        Get list of all active members
        
        Args:
            search: Search query (username or rank)
            rank: Filter by specific rank
            limit: Maximum number of results
        
        Returns:
            dict: List of members
        """
        params = {}
        if search:
            params['search'] = search
        if rank:
            params['rank'] = rank
        if limit:
            params['limit'] = limit
        
        return await self._request('GET', '/members', params=params)
    
    async def get_member(self, member_id: int) -> Dict:
        """
        Get detailed information about a specific member
        
        Args:
            member_id: Member ID
        
        Returns:
            dict: Member details including activities and rank history
        """
        return await self._request('GET', f'/members/{member_id}')
    
    async def search_member(self, name: str, field: str = 'both') -> Dict:
        """
        Search for a member by name
        
        Args:
            name: Name to search for
            field: Field to search ('discord_username', 'roblox_username', or 'both')
        
        Returns:
            dict: Search results
        """
        params = {'q': name, 'field': field}
        return await self._request('GET', '/members/search', params=params)
    
    async def change_member_rank(self, member_id: int, new_rank: str, 
                                  reason: str = None, discord_user_id: str = None) -> Dict:
        """
        Change a member's rank
        
        Args:
            member_id: Member ID
            new_rank: New rank name
            reason: Reason for rank change
            discord_user_id: Discord user ID who made the change
        
        Returns:
            dict: Rank change result
        """
        data = {
            'rank': new_rank,
            'reason': reason or 'Changed via Discord Bot',
            'promoted_by': 'Discord Bot'
        }
        
        if discord_user_id:
            data['discord_user_id'] = discord_user_id
        
        return await self._request('PATCH', f'/members/{member_id}/rank', json=data)
    
    async def add_member(self, discord_username: str, roblox_username: str = None,
                        current_rank: str = 'Aspirant', discord_user_id: str = None) -> Dict:
        """
        Add a new member to the system
        
        Args:
            discord_username: Discord username (required)
            roblox_username: Roblox username (optional)
            current_rank: Initial rank (default: Aspirant)
            discord_user_id: Discord user ID who added the member
        
        Returns:
            dict: Add member result
        """
        data = {
            'discord_username': discord_username,
            'current_rank': current_rank
        }
        
        if roblox_username:
            data['roblox_username'] = roblox_username
        
        if discord_user_id:
            data['discord_user_id'] = discord_user_id
        
        return await self._request('POST', '/members', json=data)
    
    async def remove_member(self, member_id: int, discord_user_id: str = None) -> Dict:
        """
        Remove a member (mark as inactive)
        
        Args:
            member_id: Member ID
            discord_user_id: Discord user ID who removed the member
        
        Returns:
            dict: Remove member result
        """
        data = {}
        if discord_user_id:
            data['discord_user_id'] = discord_user_id
        
        return await self._request('DELETE', f'/members/{member_id}', json=data)
    
    # ========================================
    # RANK MANAGEMENT
    # ========================================
    
    async def get_ranks(self, force_refresh: bool = False, guild_id: Optional[str] = None) -> Dict:
        """Get list of all available ranks (cached per tenant for 5 minutes)."""
        key = self._effective_cache_key(guild_id)
        now = datetime.utcnow()
        entry = self._ranks_cache.get(key)
        if not force_refresh and entry and (now - entry['time']).total_seconds() < self._cache_ttl:
            return entry['data']

        result = await self._request('GET', '/ranks', guild_id=guild_id)
        if result.get('success'):
            self._ranks_cache[key] = {'time': now, 'data': result}
            return result
        if entry:
            return entry['data']
        return result
    
    # ========================================
    # ACTIVITY MANAGEMENT
    # ========================================
    
    async def log_activity(self, member_id: int, activity_type: str,
                          description: str = None, activity_date: str = None,
                          discord_user_id: str = "Cortex",
                          quantity: int = 1) -> Dict:
        """
        Log an activity for a member

        Args:
            member_id: Member ID
            activity_type: Type of activity (Raid, Patrol, Training, Mission, Supervision, Tryout, Tryout Certification, Cancelled Training, Cancelled Tryout, Tryout Grading, Dueling Supervision/Evaluation)
            description: Activity description
            activity_date: Date in YYYY-MM-DD format (default: today)
            discord_user_id: Discord user ID who logged the activity
            quantity: Number of entries to log at once (default: 1)

        Returns:
            dict: Log activity result
        """
        data = {
            'member_id': member_id,
            'activity_type': activity_type
        }

        if description:
            data['description'] = description

        if activity_date:
            data['activity_date'] = activity_date

        if discord_user_id:
            data['discord_user_id'] = discord_user_id

        if quantity and quantity > 1:
            data['quantity'] = quantity

        return await self._request('POST', '/activity', json=data)

    
    async def remove_activity(self, activity_id: int, discord_user_id: str = None) -> Dict:
        """
        Remove an activity entry
        
        Args:
            activity_id: Activity ID to remove
            discord_user_id: Discord user ID who is removing the activity
        
        Returns:
            dict: Remove activity result with updated quota progress
        """
        data = {}
        if discord_user_id:
            data['discord_user_id'] = discord_user_id
        
        return await self._request('DELETE', f'/activity/{activity_id}', json=data)
    
    async def get_member_activities(self, member_id: int, limit: int = 20) -> Dict:
        """
        Get activities for a specific member
        
        Args:
            member_id: Member ID
            limit: Number of activities to return
        
        Returns:
            dict: List of activities
        """
        params = {'limit': limit}
        return await self._request('GET', f'/members/{member_id}/activities', params=params)
    
    async def get_member_points(self, member_id: int) -> Dict:
        """
        Get a member's current AC points and quota progress
        
        Args:
            member_id: Member ID
        
        Returns:
            dict: Member's current points and quota information
        """
        return await self._request('GET', f'/members/{member_id}/points')
    
    # ========================================
    # HELPER METHODS
    # ========================================
    
    async def find_member_by_name(self, name: str) -> Optional[Dict]:
        """
        Find a member by Discord or Roblox username
        
        Args:
            name: Name to search for
        
        Returns:
            dict or None: Member info if found, None otherwise
        """
        result = await self.search_member(name)
        
        if result.get('success') and result.get('matches'):
            return result['matches'][0]
        
        return None
    
    async def change_rank_by_name(self, member_name: str, new_rank: str,
                                   reason: str = None, discord_user_id: str = None) -> Dict:
        """
        Change a member's rank by name (convenience method)
        
        Args:
            member_name: Discord or Roblox username
            new_rank: New rank name
            reason: Reason for rank change
            discord_user_id: Discord user ID who made the change
        
        Returns:
            dict: Rank change result
        """
        # Find member first
        member = await self.find_member_by_name(member_name)
        
        if not member:
            return {
                'success': False,
                'error': 'member_not_found',
                'message': f'Could not find member with name "{member_name}"'
            }
        
        # Change rank
        return await self.change_member_rank(
            member_id=member['id'],
            new_rank=new_rank,
            reason=reason,
            discord_user_id=discord_user_id
        )

    async def remove_activities_by_type(
        self,
        member_id: int,
        activity_type: str,
        quantity: int = 1,
        discord_user_id: str = None,
    ) -> Dict:
        """
        Remove the N most-recent activity entries of a given type for a member.

        Args:
            member_id:       Member ID
            activity_type:   Activity type string (e.g. "Training", "Raid")
            quantity:        How many entries to delete (newest first, default 1)
            discord_user_id: Discord user ID for audit logging

        Returns:
            dict: Result including deleted count and updated quota_progress
        """
        data: Dict = {'activity_type': activity_type, 'quantity': quantity}
        if discord_user_id:
            data['discord_user_id'] = discord_user_id
        return await self._request(
            'DELETE', f'/members/{member_id}/activities/by-type', json=data
        )

    async def count_activities_by_type(
        self,
        member_id: int,
        activity_type: str = None,
        period_only: bool = False,
    ) -> Dict:
        """
        Count activity entries for a member, optionally filtered by type
        and/or restricted to the active AC period.

        Args:
            member_id:      Member ID
            activity_type:  If given, restrict to this type
            period_only:    If True, count only entries in the active period

        Returns:
            dict: {count, breakdown: {type: count}}
        """
        params: Dict = {}
        if activity_type:
            params['type'] = activity_type
        if period_only:
            params['period_only'] = 'true'
        return await self._request(
            'GET', f'/members/{member_id}/activities/count', params=params
        )

    async def remove_activity_by_name(
        self,
        member_name: str,
        activity_type: str,
        quantity: int = 1,
        discord_user_id: str = None,
    ) -> Dict:
        """
        Remove N most-recent activities of a type for a member looked up by name.

        Args:
            member_name:     Discord or Roblox username
            activity_type:   Activity type to remove
            quantity:        How many to remove (default 1)
            discord_user_id: Discord user ID for audit logging

        Returns:
            dict: Result or member_not_found error
        """
        member = await self.find_member_by_name(member_name)
        if not member:
            return {
                'success': False,
                'error': 'member_not_found',
                'message': f'Could not find member with name "{member_name}"',
            }
        return await self.remove_activities_by_type(
            member_id=member['id'],
            activity_type=activity_type,
            quantity=quantity,
            discord_user_id=discord_user_id,
        )

    # ========================================
    # DYNAMIC ACTIVITIES & QUOTAS
    # ========================================

    async def get_activity_types(self, force_refresh: bool = False, guild_id: Optional[str] = None) -> List[Dict]:
        """
        Get all configured active activity types from the API.
        Results are cached in-memory per tenant for 5 minutes.
        """
        key = self._effective_cache_key(guild_id)
        now = datetime.utcnow()
        entry = self._activity_types_cache.get(key)
        if not force_refresh and entry and (now - entry['time']).total_seconds() < self._cache_ttl:
            return entry['data']

        result = await self._request('GET', '/activity-types', guild_id=guild_id)
        if result.get('success'):
            data = result.get('activity_types', [])
            self._activity_types_cache[key] = {'time': now, 'data': data}
            return data

        if entry:
            return entry['data']
        return []

    async def get_rank_quotas(self, force_refresh: bool = False, guild_id: Optional[str] = None) -> List[Dict]:
        """
        Get all configured rank quotas from the API.
        Results are cached in-memory per tenant for 5 minutes.
        """
        key = self._effective_cache_key(guild_id)
        now = datetime.utcnow()
        entry = self._quotas_cache.get(key)
        if not force_refresh and entry and (now - entry['time']).total_seconds() < self._cache_ttl:
            return entry['data']

        result = await self._request('GET', '/quotas', guild_id=guild_id)
        if result.get('success'):
            data = result.get('quotas', [])
            self._quotas_cache[key] = {'time': now, 'data': data}
            return data

        if entry:
            return entry['data']
        return []

    async def get_activity_info(self, activity_name: str) -> Optional[Dict]:
        """Look up activity details by name (case-insensitive)"""
        types = await self.get_activity_types()
        name_lower = (activity_name or '').strip().lower()
        for act in types:
            if act.get('name', '').lower() == name_lower:
                return act
        return None

    async def get_titles(self, month: Optional[str] = None, guild_id: Optional[str] = None) -> Dict:
        """Fetch live monthly & cycle title standings and persisted awards for this sector."""
        params = {}
        if month:
            params['month'] = str(month).strip()
        return await self._request('GET', '/titles', params=params or None, guild_id=guild_id)

    async def get_member_by_discord_id(self, discord_id: str, guild_id: Optional[str] = None) -> Dict:
        """Resolve an active sector operative linked to the given Discord User ID."""
        return await self._request('GET', f'/members/by-discord-id/{discord_id}', guild_id=guild_id)

    async def link_discord_account(
        self,
        discord_id: str,
        roblox_username: str,
        guild_id: Optional[str] = None,
    ) -> Dict:
        """Link a Discord User ID to an operative on this sector roster."""
        return await self._request(
            'POST',
            '/members/link-discord',
            json={'discord_id': str(discord_id), 'roblox_username': roblox_username.strip()},
            guild_id=guild_id,
        )

    async def unlink_discord_account(self, discord_id: str, guild_id: Optional[str] = None) -> Dict:
        """Unlink a Discord User ID from this sector."""
        return await self._request('DELETE', f'/members/link-discord/{discord_id}', guild_id=guild_id)

    async def bulk_log_members(
        self,
        member_names: List[str],
        activity_type: str,
        quantity: int = 1,
        description: Optional[str] = None,
        discord_user_id: Optional[str] = None,
        logged_by: Optional[str] = None,
        guild_id: Optional[str] = None,
    ) -> Dict:
        """Log an activity across multiple operatives in a single API call."""
        payload = {
            'member_names': member_names,
            'activity_type': activity_type,
            'quantity': quantity,
        }
        if description:
            payload['description'] = description
        if discord_user_id:
            payload['discord_user_id'] = str(discord_user_id)
        if logged_by:
            payload['logged_by'] = logged_by
        return await self._request('POST', '/activity/bulk', json=payload, guild_id=guild_id)

    async def toggle_ia(
        self,
        member_id: int,
        reason: str = 'Discord IA Toggle',
        approved_by: str = 'Staff',
        discord_user_id: Optional[str] = None,
        guild_id: Optional[str] = None,
    ) -> Dict:
        """Toggle Inactivity Notice (IA) protection for a member."""
        payload = {'reason': reason, 'approved_by': approved_by}
        if discord_user_id:
            payload['discord_user_id'] = str(discord_user_id)
        return await self._request('POST', f'/members/{member_id}/ia', json=payload, guild_id=guild_id)

    async def toggle_exempt(
        self,
        member_id: int,
        reason: str = 'Discord Exemption Toggle',
        approved_by: str = 'Staff',
        discord_user_id: Optional[str] = None,
        guild_id: Optional[str] = None,
    ) -> Dict:
        """Toggle AC Exemption for a member."""
        payload = {'reason': reason, 'approved_by': approved_by}
        if discord_user_id:
            payload['discord_user_id'] = str(discord_user_id)
        return await self._request('POST', f'/members/{member_id}/exempt', json=payload, guild_id=guild_id)

    async def get_cycle_summary(self, guild_id: Optional[str] = None) -> Dict:
        """Fetch active AC period compliance summary and top 5 leaders."""
        return await self._request('GET', '/cycle', guild_id=guild_id)

    async def get_group_by_discord_id(self, discord_group_id: str) -> Dict:
        """
        Look up sector / group configuration by Discord Guild ID.
        
        Args:
            discord_group_id: Discord server/guild ID string
        """
        import time
        now = time.time()
        cached = self._group_cache.get(str(discord_group_id))
        if cached and (now - cached['time']) < 120:
            return cached['data']

        res = await self._request('GET', f'/groups/by-discord-id/{discord_group_id}')
        if res.get('success'):
            self._group_cache[str(discord_group_id)] = {'time': now, 'data': res}
        return res

    async def check_permission(
        self,
        discord_user_id: Optional[str] = None,
        action: str = 'view_data',
        guild_id: Optional[str] = None,
        roblox_id: Optional[str] = None,
        roles: Optional[List[str]] = None
    ) -> Dict:
        """
        Check if a Discord member has permission for an action in this guild's sector.
        Evaluates server roles directly against the sector's Rank Permissions Matrix.
        
        Args:
            discord_user_id: Caller's Discord User ID string
            action: Action string (promote, log_activity, delete_activity, view_data, manage_ac, hct)
            guild_id: Discord server/guild ID
            roblox_id: Optional Roblox ID of the caller
            roles: List of Discord server role names (e.g. ['General', 'Staff Team'])
        """
        payload = {
            'action': action
        }
        if discord_user_id:
            payload['discord_user_id'] = str(discord_user_id)
        if roles:
            payload['discord_roles'] = [str(r) for r in roles]
        if roblox_id:
            payload['roblox_id'] = str(roblox_id)
        return await self._request('POST', '/permissions/check', guild_id=guild_id, json=payload)


# Example usage in a Discord bot
if __name__ == '__main__':
    import asyncio
    
    async def example():
        # Initialize API client
        api = TFSystemAPI(
            api_url="http://localhost:5000/api/v1",
            api_key="your-api-key-here"
        )
        
        # Check system status
        status = await api.get_status()
        print(f"System Status: {status}")
        
        # Search for a member
        search_result = await api.search_member("João")
        print(f"Search Result: {search_result}")
        
        # Change rank by name
        rank_change = await api.change_rank_by_name(
            member_name="João",
            new_rank="Commander",
            reason="Promoted for outstanding performance"
        )
        print(f"Rank Change: {rank_change}")
    
    # Run example
    asyncio.run(example())