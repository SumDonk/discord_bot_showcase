"""
Bot Configuration Module
========================
Central configuration file for bot features, credentials, channels, roles, and models.

Users can toggle features on or off, configure channel IDs, and tweak parameters
here without modifying the core bot logic. Credentials belong in .env; everything
else has a sensible, public-facing default.
"""

import os
from typing import Dict, List, Optional, Tuple
from dotenv import load_dotenv

load_dotenv()


def _env_int(name: str) -> Optional[int]:
    raw = os.getenv(name)
    return int(raw) if raw and raw.isdigit() else None


# ==============================================================================
# 1. AUTHENTICATION & CREDENTIALS
# ==============================================================================
# Sensitive tokens should be defined in your .env file.
DISCORD_TOKEN: Optional[str] = os.getenv("DISCORD_TOKEN")
GEMINI_API_KEY: Optional[str] = os.getenv("GEMINI_API_KEY")
OPENROUTER_API_KEY: Optional[str] = os.getenv("OPENROUTER_API_KEY")

# Optional administrator user ID (snowflake) for master permission overrides.
# Server administrators can always use admin commands; this adds one specific
# user (for example, the bot owner) outside that server.
ADMIN_USER_ID: Optional[int] = _env_int("ADMIN_USER_ID")


def is_admin(user) -> bool:
    """True for a guild administrator or the configured ADMIN_USER_ID."""
    if user is None:
        return False
    if ADMIN_USER_ID is not None and getattr(user, "id", None) == ADMIN_USER_ID:
        return True
    permissions = getattr(user, "guild_permissions", None)
    return bool(permissions and permissions.administrator)


# ==============================================================================
# 2. BOT IDENTITY & GENERAL SETTINGS
# ==============================================================================
BOT_NAME: str = "Hailee"
COMMAND_PREFIX: str = "!"


# ==============================================================================
# 3. FEATURE TOGGLES
# ==============================================================================
ENABLE_BUDDY_SYSTEM: bool = True       # Per-user points, memories, and tone tiers
ENABLE_ROLE_SYNC: bool = True          # Manage roles from buddy points
ENABLE_VOICE_BRIDGE: bool = True       # Gemini Live audio in voice channels
ENABLE_BIRTHDAYS: bool = True          # Daily automated birthday greetings
ENABLE_MOD_LOGS: bool = False          # Log edits, deletions, and nickname changes
ENABLE_LOCAL_MODEL_PLUGIN: bool = False  # Add !hlocal / !localspeak from local_model/


# ==============================================================================
# 4. CHANNELS & DESTINATIONS (Discord Snowflake IDs)
# ==============================================================================
# Channels where the bot replies to ordinary chat without being mentioned.
# If empty, the bot only answers DMs, replies, and prefix/slash commands.
AI_CHANNEL_IDS: List[int] = [
    # 123456789012345678,
]

# Channel for daily birthday announcements.
BIRTHDAY_CHANNEL_ID: Optional[int] = _env_int("BIRTHDAY_CHANNEL_ID")

# Optional audit and moderation log channels.
DELETION_LOG_CHANNEL_ID: Optional[int] = _env_int("DELETION_LOG_CHANNEL_ID")
MODERATION_LOG_CHANNEL_ID: Optional[int] = _env_int("MODERATION_LOG_CHANNEL_ID")
NICKNAME_ALERT_CHANNEL_ID: Optional[int] = _env_int("NICKNAME_ALERT_CHANNEL_ID")


# ==============================================================================
# 5. BUDDY AFFINITY & ROLE SETTINGS
# ==============================================================================
# Points drift toward zero after this many days without a message.
BUDDY_DECAY_DAYS: int = 3
BUDDY_DECAY_STEP: int = 2

# Roles managed from buddy points. Colors are hex RGB values.
BUDDY_ROLES: Dict[str, Dict] = {
    "enemy": {"name": "Public Enemy #1", "color": 0x8B0000},          # <= -300
    "bestie": {"name": "Trusted Confidant", "color": 0xFFD700},      # >= 286
    "favorite": {"name": "Community Favorite", "color": 0x008080},   # positive leader
    "least_favorite": {"name": "Community Outcast", "color": 0x4B4B4B},  # negative leader
}


# ==============================================================================
# 6. BIRTHDAYS LIST
# ==============================================================================
# Format: user_id: (month, day, birth_year)
BIRTHDAYS: Dict[int, Tuple[int, int, int]] = {
    # 123456789012345678: (2, 25, 1995),
}


# ==============================================================================
# 7. AI MODELS & RUNTIME SETTINGS
# ==============================================================================
# Gemini models tried in order. The first healthy one answers; 429 and 5xx
# responses walk down the list. Keep every id available to your API key.
GEMINI_MODELS: List[str] = [
    "gemini-3.1-flash-lite-preview",
    "gemini-3.5-flash",
    "gemini-3.1-pro-preview",
]

# /whois reads a lot of channel history, so it gets a slightly heavier chain.
WHOIS_MODELS: List[str] = [
    "gemini-3.5-flash",
    "gemini-3.1-pro-preview",
    "gemini-3.1-flash-lite-preview",
]

# Gemini Live bidirectional audio model and voice.
GEMINI_LIVE_MODEL: str = "gemini-3.1-flash-live-preview"
GEMINI_LIVE_VOICE: str = "Aoede"

# Default engine for /hailee: gemini, openrouter, or local.
# /setmodel persists changes to model_settings.json (gitignored).
PRIMARY_ENGINE: str = os.getenv("PRIMARY_ENGINE", "gemini")
OPENROUTER_MODEL: str = os.getenv("OPENROUTER_MODEL", "liquid/lfm-2.5-2.6b:free")
LOCAL_MODEL_ENDPOINT: str = os.getenv(
    "LOCAL_MODEL_ENDPOINT", "http://localhost:1234/v1/chat/completions"
)
LOCAL_MODEL_NAME: str = os.getenv("LOCAL_MODEL_NAME", "")

# Runtime cooldown multiplier, adjusted by commands and random chat activity.
heat: int = 1
