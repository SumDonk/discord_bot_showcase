"""
In-memory cache for Gemini Interactions API interaction IDs and message anchors.
Stores (interaction_id, last_message_id) per Discord channel/DM.
"""

from typing import Optional, Tuple


class ChannelInteractionCache:
    def __init__(self):
        # Key: (guild_id, channel_id)
        # Value: (interaction_id, last_message_id)
        self._cache: dict[Tuple[Optional[int], int], Tuple[str, int]] = {}

    def get_interaction(self, guild_id: Optional[int], channel_id: int) -> Tuple[Optional[str], Optional[int]]:
        """Returns (interaction_id, last_message_id) or (None, None)."""
        key = (guild_id, channel_id)
        return self._cache.get(key, (None, None))

    def set_interaction(self, guild_id: Optional[int], channel_id: int, interaction_id: str, last_message_id: int) -> None:
        """Stores the interaction_id along with the message snowflake anchor."""
        key = (guild_id, channel_id)
        self._cache[key] = (interaction_id, last_message_id)
        target = f"guild {guild_id}, channel {channel_id}" if guild_id else f"DM {channel_id}"
        print(f"[InteractionCache] Stored interaction ID & anchor for {target} (msg_id: {last_message_id})")

    def clear_interaction(self, guild_id: Optional[int], channel_id: int) -> None:
        key = (guild_id, channel_id)
        if key in self._cache:
            del self._cache[key]
            target = f"channel {channel_id}" if guild_id else f"DM {channel_id}"
            print(f"[InteractionCache] Cleared interaction ID for {target}")

    def stats(self) -> dict:
        return {
            "total_cached_channels": len(self._cache),
            "channels": list(self._cache.keys())
        }
