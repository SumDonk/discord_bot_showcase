import asyncio
import audioop
import base64
import os
import re
import tempfile
import time
from datetime import datetime
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Optional

import ffmpeg
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from google import genai
from google.genai import errors
from google.genai import types

import config
import engines
import buddy_system
import personalities
from interaction_cache import ChannelInteractionCache

load_dotenv()
OPENROUTER_API_KEY = config.OPENROUTER_API_KEY
GEMINI_API_KEY = config.GEMINI_API_KEY
LIVE_MODEL_ID = config.GEMINI_LIVE_MODEL
GEMINI_SEND_TIMEOUT = 8.0
# The SDK ships with no HTTP timeout, so a stalled request would block forever, and its
# default retry policy is 4 attempts that honour Retry-After -- one measured 503 leg cost
# 95s while re-uploading the whole video each time. Timeout is set below and the internal
# retry is disabled so _generate_interaction_with_fallback owns the retry/fallback policy.
#
# 90s per request, not 180s: healthy video turns measured on this key were 3-24s, while a
# saturated model held the socket for the whole 180s and then failed. A shorter per-request
# budget buys room to try another model inside the same total budget instead.
GEMINI_HTTP_TIMEOUT_MS = 90_000
# Hard cap for a single request, and for the whole turn including model swaps. Never let
# one backend decide how long the bot waits. The per-request wait_for sits just above the
# SDK timeout so the SDK's own, more specific error usually wins and wait_for is backstop
# only; both paths walk the chain, so the order is only about log clarity.
INTERACTION_TIMEOUT_SECONDS = 100
INTERACTION_TOTAL_TIMEOUT_SECONDS = 240
# Minimum slice still worth spending on a *different* model. Healthy video turns on this
# key measured 3-24s, so 20s is enough to be useful; below that we stop and fail fast.
INTERACTION_MIN_RETRY_BUDGET_SECONDS = 20

# Videos above VIDEO_FILES_API_THRESHOLD_BYTES go through the Files API instead of inline
# base64. Inline is one request and needs no cleanup, but the bytes are re-sent on every
# retry and fallback model; 20MB inline is ~27MB of base64 per attempt. Measured on this
# key: upload 2.2s -> ACTIVE 6.6s, then the interaction itself is faster because the
# payload is a URI. Free tier caps Files storage at 2GB and auto-expires uploads.
VIDEO_FILES_API_THRESHOLD_BYTES = 5 * 1024 * 1024
VIDEO_FILES_POLL_SECONDS = 180
# Safety cap for inline fallback if Files API fails/times out: Gemini rejects >100MB total
# request payloads (base64 adds ~33% overhead), and larger reads bloat memory on a Pi.
MAX_INLINE_VIDEO_FALLBACK_BYTES = 50 * 1024 * 1024
# How long a posted video stays recallable. Free-tier Files uploads measured ~2 days; the
# real limit is the storage quota (2GB), not this constant.
VIDEO_REMEMBER_SECONDS = 60 * 60 * 24

client = genai.Client(
    http_options={
        "api_version": "v1beta",
        "timeout": GEMINI_HTTP_TIMEOUT_MS,
        # The SDK retries internally and honours Retry-After: one measured 503 leg cost
        # 4 full requests and 95s, re-uploading the whole video every time. The fallback
        # loop in _generate_interaction_with_fallback owns retry policy, so one attempt.
        # google-genai >= 3.x applies attempts=1 (max_retries=0) to both legacy transports
        # and the Interactions layer.
        "retry_options": {"attempts": 1},
    },
    api_key=GEMINI_API_KEY,
)

interaction_cache = ChannelInteractionCache()

# ---------------------------------------------------------------------------
# Debug footer: /debug toggles a 🔧 line on Hailee replies.
# Persisted in model_settings.json via engines so it survives a restart.
# Each generate call starts a fresh capture (ContextVar, so concurrent
# messages in different channels cannot overwrite each other); the fallback
# loop records model/timing/error details into it and the caller renders
# the footer only when the toggle is ON. OFF keeps replies byte-identical.
# ---------------------------------------------------------------------------
_debug_info_ctx: ContextVar = ContextVar("hailee_debug_info", default=None)
_last_debug_info: dict = {}


def _begin_debug_capture() -> dict:
    info: dict = {
        "started_at": time.time(),
        "models_tried": [],
        "outcomes": [],
        "successful_model": None,
        "attempts": 0,
        "elapsed": 0.0,
        "recoveries": [],
        "last_error": None,
        "provider": None,
        "delivery": None,
        "file_size_bytes": None,
        "upload_seconds": None,
        "duration_seconds": None,
        "tool_calls": None,
    }
    _debug_info_ctx.set(info)
    return info


def _ensure_debug_info() -> dict:
    info = _debug_info_ctx.get()
    if info is None:
        info = _begin_debug_capture()
    return info


def get_active_debug_info() -> Optional[dict]:
    return _debug_info_ctx.get()


def _short_model_name(name) -> str:
    text = str(name or "")
    text = text.replace("models/", "")
    if text.startswith("gemini-"):
        text = text[len("gemini-"):]
    return text


def format_debug_footer(info=None, error=None) -> str:
    """Single-line 🔧 footer, or '' when debug is OFF."""
    try:
        if not engines.is_debug_enabled():
            return ""
    except Exception:
        return ""
    if info is None:
        info = get_active_debug_info() or _last_debug_info or {}
    parts: list[str] = []
    success_model = info.get("successful_model")
    if success_model:
        parts.append(f"model {_short_model_name(success_model)}")
    elif info.get("models_tried"):
        parts.append("tried " + ", ".join(_short_model_name(m) for m in info["models_tried"][:5]))
    elapsed = info.get("elapsed") or 0.0
    if elapsed:
        parts.append(f"{elapsed:.1f}s")
    attempts = info.get("attempts") or 0
    if attempts > 1:
        parts.append(f"{attempts} attempt(s)")
    if info.get("provider"):
        op = info.get("successful_model")
        if info.get("provider") != "gemini" and op:
            parts.append(f"{info['provider']} ({op})")
        elif info.get("provider") != "gemini":
            parts.append(f"{info['provider']}")
    delivery = info.get("delivery")
    size = info.get("file_size_bytes")
    if delivery and size:
        size_text = f"{size / 1024 / 1024:.1f} MiB" if size >= 1024 * 1024 else f"{size / 1024:.0f} KB"
        if delivery == "files" and info.get("upload_seconds"):
            parts.append(f"files {size_text} (upload {info['upload_seconds']:.1f}s)")
        else:
            parts.append(f"{delivery} {size_text}")
    elif info.get("duration_seconds"):
        parts.append(f"{info['duration_seconds']:.0f}s clip")
    if info.get("tool_calls"):
        parts.append(f"{info['tool_calls']} tool(s)")
    outcomes = info.get("outcomes") or []
    if outcomes:
        parts.append(" → ".join(outcomes[:5]))
    recoveries = info.get("recoveries") or []
    for rec in recoveries[:2]:
        parts.append(str(rec)[:80])
    if error is not None:
        status = None
        try:
            status = api_error_status(error)
        except Exception:
            status = None
        detail = f"{type(error).__name__}: {str(error)[:140].strip()}"
        if status:
            detail = f"HTTP {status} · {detail}"
        parts.append(f"FAILED · {detail[:180]}")
    elif info.get("last_error") and not success_model and not info.get("provider"):
        parts.append(f"FAILED · {str(info['last_error'])[:140]}")
    if not parts:
        return ""
    line = " · ".join(parts)
    if len(line) > 320:
        line = line[:317] + "..."
    return f"\n> 🔧 {line}"


def append_debug_footer(text: str, info=None, error=None) -> str:
    footer = format_debug_footer(info, error)
    if not footer:
        return text
    return f"{text.rstrip()}{footer}" if text else footer.lstrip("\n")


def debug_footer_for_error(exc) -> str:
    info = getattr(exc, "_hailee_debug", None) or get_active_debug_info() or _last_debug_info or None
    return format_debug_footer(info, exc)


def _attach_debug_to_error(exc, info=None):
    global _last_debug_info
    try:
        if info is None:
            info = get_active_debug_info()
        if info is not None:
            exc._hailee_debug = info
            _last_debug_info = dict(info)
    except Exception:
        pass


def _publish_debug(info):
    global _last_debug_info
    try:
        _last_debug_info = dict(info)
    except Exception:
        pass

current_model_index = 0
rate_limit_first_occurred_at = None
RATE_LIMIT_RESET_SECONDS = 24 * 60 * 60

# /whois reads up to 50 past messages, so it benefits from a heavier model than the
# default lightweight chat chain. Kept as a short chain (rather than the single pinned
# model the old code used) so a rate limit still falls back instead of erroring.
WHOIS_MODELS = list(config.WHOIS_MODELS)

DISCORD_MESSAGE_LIMIT = 2000


def adjust_buddy_points(discord_user_id: str, amount: int, reasoning: str = "") -> str:
    """Adjust buddy points for a Discord user based on interaction quality and tone.

    Args:
        discord_user_id: The Discord user ID being adjusted.
        amount: Integer amount to adjust by: -3, -2, -1, 1, 2, or 3. NEVER 0. Do NOT exceed 3 or go below -3.
        reasoning: Short internal reasoning for adjusting points.
    """
    return buddy_system.adjust_buddy_points(discord_user_id, amount, reasoning)


def manage_memory(discord_user_id: str, action: str, key: str = "", value: str = "") -> str:
    """Store or forget one short keyed fact about a Discord user.

    Args:
        discord_user_id: The Discord user ID.
        action: 'set' to store or update one slot, 'forget' to delete one slot.
        key: Short snake_case slot name such as pet, job, hobby, music, games, food, birthday, joke.
            The keys pronouns, age_band, region, work and nickname update their profile instead.
        value: The fact, under 90 characters, phrased about the user (required for 'set').
    """
    return buddy_system.manage_memory(discord_user_id, action, key=key, value=value)


def manage_relationship(discord_user_id: str, action: str, reasoning: str = "") -> str:
    """Promote the one Trusted Confidant or step them down."""
    return buddy_system.manage_relationship(discord_user_id, action, reasoning)


TOOL_MAP = {
    "adjust_buddy_points": adjust_buddy_points,
    "manage_memory": manage_memory,
    "manage_relationship": manage_relationship,
}

TOOLS_SCHEMA = [
{
        "type": "function",
        "name": "adjust_buddy_points",
        "description": "Adjust buddy points for a Discord user based on interaction quality and tone. Must pick an allowed value from -3 to 3.",
        "parameters": {
            "type": "object",
            "properties": {
                "discord_user_id": {
                    "type": "string",
                    "description": "The Discord user ID being adjusted"
                },
                "amount": {
                    "type": "integer",
                    "description": "The integer amount to adjust points by. Must strictly be one of: -3, -2, -1, 1, 2, 3. NEVER 0.",
                    "enum": [-3, -2, -1, 1, 2, 3]
                },
                "reasoning": {
                    "type": "string",
                    "description": "Short internal reasoning for adjusting points"
                }
            },
            "required": ["discord_user_id", "amount"]
        }
    },
    {
        "type": "function",
        "name": "manage_memory",
        "description": "Store or forget ONE short fact about a Discord user. Max 8 facts per user, plus a small profile.",
        "parameters": {
            "type": "object",
            "properties": {
                "discord_user_id": {
                    "type": "string",
                    "description": "The Discord user ID"
                },
                "action": {
                    "type": "string",
                    "description": "'set' stores or overwrites one slot, 'forget' deletes one slot",
                    "enum": ["set", "forget"]
                },
                "key": {
                    "type": "string",
                    "description": "Short snake_case slot: pet, job, hobby, music, games, food, birthday, joke, project. Profile keys: pronouns, age_band, region, work, nickname."
                },
                "value": {
                    "type": "string",
                    "description": "The fact, under 90 characters, phrased about the user. Required for 'set'."
                }
            },
            "required": ["discord_user_id", "action", "key"]
        }
    },
    {
        "type": "function",
        "name": "manage_relationship",
        "description": "Promote or demote the one Trusted Confidant seat. Requires 286+ points and real earned trust.",
        "parameters": {
            "type": "object",
            "properties": {
                "discord_user_id": {
                    "type": "string",
                    "description": "The Discord user ID"
                },
                "action": {
                    "type": "string",
                    "description": "Action to perform: 'promote_confidant' or 'demote_confidant'",
                    "enum": ["promote_confidant", "demote_confidant"]
                },
                "reasoning": {
                    "type": "string",
                    "description": "Reasoning for giving or removing the confidant seat"
                }
            },
            "required": ["discord_user_id", "action"]
        }
    }
]

IGNORED_COMMAND_PREFIXES = (
    "!buddypoints", "!setpoints", "!clearmemories", "!addmemory",
    "!join", "!speak", "!s ", "!leave", "!hailee", "!h ", "!hailee2",
    "!setmodel", "!debug", "/hailee", "/hailee2", "/setmodel", "/debug",
    "/whois", "/logic-check", "/join", "/speak", "/leave"
)

LIVE_TOOLS = [
    types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name=tool["name"],
                description=tool["description"],
                parameters_json_schema=tool["parameters"],
                behavior=types.Behavior.BLOCKING,
            )
            for tool in TOOLS_SCHEMA
        ]
    )
]

CONFIG = types.LiveConnectConfig(
    response_modalities=[types.Modality.AUDIO],
    system_instruction=(
        f"{personalities.BASE}\n\n"
        "VOICE CHAT & AUDIO RULES:\n"
        "- You are currently speaking in a Discord voice channel.\n"
        "- DYNAMIC PERSONALITY & VOICE SHIFTING: Your attitude, conversational style, and vocal delivery (warmth, pitch, sarcasm, enthusiasm, warm versus dismissive tone) MUST dynamically adapt to match the '[Personality & Tone Directive]' provided for each speaker based on their buddy affinity points.\n"
        "- CRITICAL: Execute all tools SILENTLY in the background. NEVER speak about tool names, point calculations, memory errors, memory or confidant tools, or internal reasoning aloud.\n"
        "- Your spoken audio must ONLY contain your natural conversational reply to the speaker. Never read prompt headers, speaker tags, or instructions aloud.\n"
        "- NO WRITTEN EMOTICONS: never write, spell out, or describe kaomoji, emoji, or asterisk stage directions while speaking. "
        "Express that energy with pitch, pace, volume, and word choice instead."
    ),
    temperature=1,
    top_p=0.95,
    speech_config=types.SpeechConfig(
        voice_config=types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=config.GEMINI_LIVE_VOICE)
        )
    ),
    output_audio_transcription=types.AudioTranscriptionConfig(),
    tools=LIVE_TOOLS,
)


def _extract_interaction_text_or_none(response):
    if not response:
        return None

    # Set by the tool loop in _generate_interaction_with_fallback when the final
    # turn's text was a tool meta-summary and an earlier turn's in-character text
    # was chosen instead. Preferring it here means every caller (text, image,
    # video, whois, ...) gets the chosen reply without a signature change.
    chosen = getattr(response, "_hailee_reply_text", None)
    if chosen:
        return chosen

    output_text = getattr(response, "output_text", None)
    if output_text:
        return output_text

    text_parts = []
    steps = getattr(response, "steps", []) or []
    for step in steps:
        contents = getattr(step, "content", []) or []
        for content in contents:
            if isinstance(content, dict):
                text = content.get("text")
                if text:
                    text_parts.append(text)
            elif hasattr(content, "text") and content.text:
                text_parts.append(content.text)

    if text_parts:
        return "\n".join(text_parts).strip()

    outputs = getattr(response, "outputs", []) or []
    for out in outputs:
        out_type = getattr(out, "type", None)
        out_text = getattr(out, "text", None)
        if out_type == "text" and out_text:
            text_parts.append(out_text)

    if text_parts:
        return "\n".join(text_parts).strip()

    return None


def _extract_interaction_text(response) -> str:
    text = _extract_interaction_text_or_none(response)
    if text:
        return text
    return "..."


# ---------------------------------------------------------------------------
# Tool meta-summary guard.
#
# Observed failure: the follow-up turn
# after a function_result, the model sometimes narrates the tool execution
# ("The tool call was successful. I have adjusted the points ...") instead of
# answering in character. The tool itself worked -- buddy points moved -- only
# the narration failed. The patterns below match that self-reporting shape.
# A genuine in-character reply should never contain them (the system prompt's
# IMMERSION RULE forbids talking about tools/points), so a false positive only
# swaps the final text for an earlier turn's text; it never drops the reply.
# ---------------------------------------------------------------------------
_TOOL_META_PATTERNS = (
    r"\btool call was successful\b",
    r"\btool (?:call|result|execution) (?:was|has been) (?:successful|completed)\b",
    r"\bi have (?:successfully )?(?:adjusted|responded|updated|saved|stored|deleted|forgot|started|broken up)\b",
    r"\bi adjusted (?:the |your |their )?points\b",
    r"\bi responded to (?:the )?user'?s\b",
    r"\bthe tool call\b",
)


def _looks_like_tool_meta_summary(text) -> bool:
    if not text:
        return False
    lowered = str(text).lower()
    return any(re.search(pattern, lowered) for pattern in _TOOL_META_PATTERNS)


def _pick_reply_text(final_text, earlier_texts):
    """Choose what the user sees after the tool loop.

    Prefer the final turn's text. Only when it is empty or a tool meta-summary
    do we fall back to the first earlier turn text that is neither empty nor
    meta. If no earlier text qualifies, the final text is returned unchanged
    (a meta reply is better than no reply, and it stays visible in logs).
    """
    if final_text and not _looks_like_tool_meta_summary(final_text):
        return final_text
    for earlier in earlier_texts or []:
        if earlier and not _looks_like_tool_meta_summary(earlier):
            return earlier
    return final_text


def _step_types(response):
    steps = getattr(response, "steps", None) or []
    return [getattr(step, "type", type(step).__name__) for step in steps]


def _text_excerpt(text, limit=180):
    cleaned = " ".join(str(text or "").split())
    return cleaned[:limit]


def _execute_tool_calls_from_response(response):
    if not response:
        return []

    tool_results = []
    executed_call_ids = set()

    steps = getattr(response, "steps", None) or []
    for idx, step in enumerate(steps):
        step_type = getattr(step, "type", None)
        step_id = getattr(step, "id", None) or getattr(step, "call_id", None) or f"call_{idx}"

        if step_type == "function_call":
            if step_id in executed_call_ids:
                continue
            executed_call_ids.add(step_id)

            fn_name = getattr(step, "name", None)
            fn_args = getattr(step, "arguments", None) or getattr(step, "args", {}) or {}

            if fn_name in TOOL_MAP:
                try:
                    res_str = TOOL_MAP[fn_name](**fn_args)
                    tool_results.append({
                        "type": "function_result",
                        "call_id": step_id,
                        "name": fn_name,
                        "result": res_str
                    })
                except Exception as e:
                    tool_results.append({
                        "type": "function_result",
                        "call_id": step_id,
                        "name": fn_name,
                        "result": f"Error: {e}"
                    })

        contents = getattr(step, "content", None) or []
        for c_idx, content in enumerate(contents):
            fc = getattr(content, "function_call", None) if not isinstance(content, dict) else content.get("function_call")
            if fc:
                fc_name = getattr(fc, "name", None) if not isinstance(fc, dict) else fc.get("name")
                fc_args = (getattr(fc, "args", None) or getattr(fc, "arguments", None)) if not isinstance(fc, dict) else (fc.get("args") or fc.get("arguments"))
                fc_id = (getattr(fc, "id", None) or getattr(fc, "call_id", None)) if not isinstance(fc, dict) else (fc.get("id") or fc.get("call_id"))
                cid = fc_id or f"call_{idx}_{c_idx}"

                if cid in executed_call_ids:
                    continue
                executed_call_ids.add(cid)

                if fc_name in TOOL_MAP:
                    try:
                        res_str = TOOL_MAP[fc_name](**fc_args or {})
                        tool_results.append({
                            "type": "function_result",
                            "call_id": cid,
                            "name": fc_name,
                            "result": res_str
                        })
                    except Exception as e:
                        tool_results.append({
                            "type": "function_result",
                            "call_id": cid,
                            "name": fc_name,
                            "result": f"Error: {e}"
                        })

    return tool_results


def _reset_model_index_if_needed():
    global current_model_index, rate_limit_first_occurred_at

    if rate_limit_first_occurred_at is None:
        return

    if time.time() - rate_limit_first_occurred_at >= RATE_LIMIT_RESET_SECONDS:
        current_model_index = 0
        rate_limit_first_occurred_at = None


# google-genai raises two unrelated exception hierarchies. The old generateContent path
# raises google.genai.errors.APIError, which carries the HTTP status on .code. The
# Interactions API raises classes from google.genai._gaos.lib.compat_errors, which carry
# it on .status_code and are NOT errors.APIError instances. `except errors.APIError`
# therefore never matched anything from interactions.create, which silently turned the
# 429 model swap, the 503 retry and the 400 cache eviction into dead code: every API
# error fell through to the catch-all and aborted the request instead of recovering.
try:
    from google.genai._gaos.lib.compat_errors import (
        APIStatusError as _NextGenAPIError,
        APIConnectionError as _NextGenConnectionError,
    )
except Exception:  # SDK layout changed; the legacy type alone still covers us
    _NextGenAPIError = None
    _NextGenConnectionError = None

API_ERROR_TYPES = tuple(
    t for t in (errors.APIError, _NextGenAPIError) if isinstance(t, type)
)

# Transport failures (APITimeoutError subclasses APIConnectionError) carry no HTTP status
# at all, so they are matched separately: they mean "no answer", not "answer: no".
TRANSPORT_ERROR_TYPES = tuple(
    t for t in (_NextGenConnectionError,) if isinstance(t, type)
)


def api_error_status(exc) -> Optional[int]:
    """HTTP status from either exception hierarchy (.code legacy, .status_code next-gen)."""
    for attribute in ("code", "status_code"):
        value = getattr(exc, attribute, None)
        if isinstance(value, int):
            return value
    match = re.search(r"Error code:\s*(\d{3})", str(exc))
    return int(match.group(1)) if match else None


def is_retryable_model_status(status) -> bool:
    """Model saturated rather than request rejected.

    Measured on a free tier key: video returned 503 "currently experiencing high
    demand" on one lightweight model while text and image calls on that same model
    returned 200 in the same minute. Saturation is per model *and per modality*, so
    the answer is a different model, not a retry of the same one.
    """
    return status in (429, 500, 502, 503, 504)


# Short-lived circuit breaker. Walking the chain recovers a single turn, but without it
# every later turn starts again at the same dead model and pays for it again: measured on
# a model can be rate-limited or hanging, so one video cost two full 90s timeouts (192s) before reaching
# a model that worked. Cooling a failed model for a couple of minutes makes the *next* turn
# start at a model that answers.
MODEL_COOLDOWN_SECONDS = 120
MODEL_COOLDOWN_RATE_LIMIT_SECONDS = 15 * 60
_model_cooldowns: dict = {}


def _mark_model_cooling(model_name, seconds=MODEL_COOLDOWN_SECONDS):
    _model_cooldowns[model_name] = time.time() + seconds


def _model_is_cooling(model_name) -> bool:
    until = _model_cooldowns.get(model_name)
    if until is None:
        return False
    if time.time() >= until:
        _model_cooldowns.pop(model_name, None)
        return False
    return True


def _next_live_model_index(model_list, start_index):
    """First index at or after start_index whose model is not cooling, else None."""
    for index in range(max(start_index, 0), len(model_list)):
        if not _model_is_cooling(model_list[index]):
            return index
    return None


def clean_message(text: str) -> str:
    if not text:
        return ""

    text = text.replace("@everyone", "").replace("@here", "")
    text = re.sub(r"<@!?(\d+)>", "", text)
    text = re.sub(r"<@&(\d+)>", "", text)
    text = re.sub(r"<#(\d+)>", "", text)

    trimmed = text.strip()
    if trimmed.lower().startswith("!hailee2 "):
        trimmed = trimmed[9:].strip()
    elif trimmed.lower() == "!hailee2":
        trimmed = ""
    elif trimmed.lower().startswith("!hailee "):
        trimmed = trimmed[8:].strip()
    elif trimmed.lower().startswith("!h "):
        trimmed = trimmed[3:].strip()
    elif trimmed.lower() in ("!hailee", "!h"):
        trimmed = ""

    return trimmed


# ---------------------------------------------------------------------------
# Kaomoji / emoticon scrubbing for the voice bridge.
# In chat, a well-placed (￣▽￣) is part of the persona. In a spoken reply it is
# dead weight: the TTS either skips it or reads the punctuation out loud, and the
# transcript that lands in the channel turns into soup. Applied to voice output
# only, never to text replies.
# ---------------------------------------------------------------------------

# The kaomoji "alphabet": symbols, box drawing, arrows, dingbats, modifier
# letters, combining marks, plus the non-Latin scripts faces borrow eyes from
# (Greek omega, Cyrillic de, Thai, Kannada, Hangul, fullwidth forms). Latin
# letters are deliberately absent, so prose and parenthetical asides survive.
_FACE_RANGES = (
    (0x00A1, 0x00BF),  # ¬ ¯
    (0x0250, 0x02FF),  # IPA + modifier letters: ʖ ˘ ˙ ˚ ˜
    (0x0300, 0x036F),  # combining marks: ͡ ͜
    (0x0370, 0x03FF),  # Greek: ω ο υ θ
    (0x0400, 0x04FF),  # Cyrillic: д
    (0x0500, 0x052F),
    (0x0590, 0x05FF),
    (0x0600, 0x06FF),  # Arabic: و
    (0x0900, 0x097F),
    (0x0C00, 0x0CFF),  # Kannada: ಠ
    (0x0E00, 0x0E7F),  # Thai: ง ว ๑
    (0x1100, 0x11FF),  # Hangul jamo
    (0x1D00, 0x1D7F),
    (0x1DA0, 0x1DFF),
    (0x2010, 0x206F),  # ⁄ and friends
    (0x20A0, 0x20CF),
    (0x2100, 0x2BFF),  # arrows, box drawing, shapes, ♡ ♥ ✧ ❀ ┻ ━
    (0x2DC0, 0x2DFF),
    (0x3000, 0x30FF),  # CJK punctuation, kana, ツ, ﾉ-side katakana
    (0x31F0, 0x31FF),
    (0xAC00, 0xD7A3),  # Hangul syllables: 눈
    (0xFE00, 0xFEFF),  # variation selectors, presentation forms: ﹏ ﻌ
    (0xFF00, 0xFF66),  # fullwidth forms: － ！ ？ ｒ ｎ ｏ ｗ
    (0xFF61, 0xFF9F),  # halfwidth katakana: ﾉ ﾒ ﾛ ﾚ ﾝ ﾅ ﾟ
    (0xFF9E, 0xFFE6),  # halfwidth marks, ￥ ￣ (overline, not circumflex)
)
_FACE_CLASS = "[" + "".join(f"\\u{lo:04x}-\\u{hi:04x}" for lo, hi in _FACE_RANGES) + "]"

_KAOMOJI_MARKER = re.compile(_FACE_CLASS)
_KAOMOJI_LEFTOVER = re.compile(_FACE_CLASS + "+")
_KAOMOJI_WORD = re.compile(r"[A-Za-z]{3,}")
_KAOMOJI_BRACKET = re.compile(r"[(\uff08][^()\uff08\uff09\n]{1,48}[)\uff09]")
_KAOMOJI_EMPTY = re.compile(r"\s*[(\uff08]\s*[)\uff09]\s*")
# ASCII-only bracket contents that still read as a face: at least one feature
# character, no real word, and very few letters ((o_O) yes, (nodejs) no).
_KAOMOJI_FEATURE = re.compile(r"[~^_=<>|/;\\]")
_KAOMOJI_TOO_MANY_LETTERS = re.compile(r"[A-Za-z]{5,}")
# Faces with no brackets at all, checked before bracket handling so the nested
# parens of the classic shrug do not confuse the group matcher.
_KAOMOJI_BARE = re.compile(
    r"\u00af\\_\(\u30c4\)_/\u00af"
    r"|(?:[>]?)[;:=]3\b|[OoUu]w[WwOoUu]\b|[Qq][AaWw][QqOo]|[Tt]?_[Tt]"
    r"|\bzz[Zz]\b|[Oo]rz|[>\uff1c]<[_.\-]>|[xX]_[xX]|-_-|\u30de\u30eb+"
)


def _bracket_is_face(chunk: str) -> bool:
    """True when a bracket pair holds an emoticon rather than an aside."""
    inner = chunk[1:-1]
    if _KAOMOJI_MARKER.search(inner):
        return True
    stripped = inner.strip()
    if not stripped or len(stripped) > 24:
        return False
    if _KAOMOJI_WORD.search(stripped) or _KAOMOJI_TOO_MANY_LETTERS.search(stripped):
        return False
    return bool(_KAOMOJI_FEATURE.search(stripped)) and sum(c.isalpha() for c in stripped) <= 4


def strip_kaomoji(text: str) -> str:
    """Remove kaomoji/emoticon faces from text that is about to be spoken aloud."""
    if not text:
        return ""
    cleaned = _KAOMOJI_BARE.sub(" ", text)
    cleaned = _KAOMOJI_BRACKET.sub(
        lambda m: " " if _bracket_is_face(m.group(0)) else m.group(0), cleaned
    )
    cleaned = _KAOMOJI_EMPTY.sub(" ", cleaned)
    # Orphan frame characters left behind by a removed face: ノ  ╭  ¯  ♡  ￣
    cleaned = _KAOMOJI_LEFTOVER.sub(" ", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([,.!?;:])", r"\1", cleaned)
    return cleaned.strip()


def _format_discord_message_line(msg: discord.Message) -> Optional[str]:
    content = msg.content.strip()
    if any(content.lower().startswith(p) for p in IGNORED_COMMAND_PREFIXES):
        return None

    cleaned = clean_message(content)
    attachments_note = ""
    if msg.attachments:
        media_names = ", ".join([att.filename for att in msg.attachments])
        attachments_note = f" [sent media: {media_names}]"

    final_text = f"{cleaned}{attachments_note}".strip()
    if not final_text:
        return None

    return f"{msg.author.display_name}: {final_text}"


async def _build_conversation_history_from_discord(message):
    """Recent channel history ending with the current message.

    When the current message is a Discord Reply, history is anchored at the
    replied-to message: the messages before it plus the target itself, then
    the reply. Pulling the newest channel messages instead would bury the
    target under everything sent after it and answer the wrong context.
    The [Replying to ...] quote is included in the current line here, so
    rebuild fallbacks (thread expiry, 400/403/404) keep it too instead of
    dropping it as the old implementation did.
    """
    referenced = await _fetch_referenced_message(message)
    prefix = _format_reply_prefix(referenced) if referenced is not None else ""
    messages = []
    anchored = False
    if referenced is not None and getattr(message, "channel", None) is not None:
        try:
            async for msg in message.channel.history(
                limit=9, before=discord.Object(id=referenced.id), oldest_first=False
            ):
                if msg.id == message.id:
                    continue
                cleaned = clean_message(msg.content)
                if cleaned:
                    messages.append(f"{msg.author.display_name}: {cleaned}")
            messages.reverse()
            target_clean = clean_message(getattr(referenced, "content", "") or "").strip()
            if not target_clean and getattr(referenced, "attachments", None):
                try:
                    names = ", ".join(att.filename for att in referenced.attachments)
                    target_clean = f"[sent media: {names}]"
                except Exception:
                    target_clean = ""
            if target_clean:
                try:
                    who = referenced.author.display_name
                except Exception:
                    who = "someone"
                messages.append(f"{who}: {target_clean}")
            anchored = True
            print(f"[AnchoredHistory] history anchored at replied-to message "
                  f"{referenced.id} ({len(messages)} context lines)")
        except Exception as e:
            print(f"[AnchoredHistory] anchored fetch failed ({e}); "
                  f"falling back to newest messages")
            messages = []
            anchored = False
    if not anchored and getattr(message, "channel", None) is not None:
        async for msg in message.channel.history(limit=10, oldest_first=False):
            if msg.id == message.id:
                continue
            cleaned = clean_message(msg.content)
            if cleaned:
                messages.append(f"{msg.author.display_name}: {cleaned}")
        messages.reverse()
    current_clean = clean_message(message.content)
    current_content = f"{prefix}{current_clean}".strip() if prefix else current_clean
    messages.append(f"{message.author.display_name}: {current_content}")
    return "\n".join(messages)


async def _build_delta_history_from_discord(channel, last_message_id: int, current_message_id: int) -> list:
    delta_lines = []
    bot_seen = 0
    try:
        async for msg in channel.history(after=discord.Object(id=last_message_id), limit=30, oldest_first=True):
            if msg.id == current_message_id:
                continue
            if msg.author.bot:
                # The first bot message after the anchor is the reply the
                # cached interaction already produced, so it is in the
                # server-side thread and skipped. Later bot messages (e.g.
                # an anchored reply that deliberately did not overwrite the
                # cache, or an image/video reply the text thread never saw)
                # are NOT in that thread, so include them or the next turn
                # diverges from what was actually said in Discord.
                bot_seen += 1
                if bot_seen == 1:
                    continue
                line = _format_discord_message_line(msg)
                if line:
                    line = line.split("\n> 🔧")[0].strip()
                    if line:
                        delta_lines.append(line)
                continue
            line = _format_discord_message_line(msg)
            if line:
                delta_lines.append(line)
    except Exception as e:
        print(f"[DeltaHistory] Error fetching delta: {e}")
        return []
    return delta_lines


async def _fetch_referenced_message(message):
    """Resolve a Discord reply to the actual Message, or None.

    Discord fills MessageReference.resolved/cached_message when the target is
    in the local cache; otherwise we fetch it. Never raises.
    """
    ref = getattr(message, "reference", None)
    if ref is None or getattr(ref, "message_id", None) is None:
        return None
    resolved = getattr(ref, "resolved", None)
    if isinstance(resolved, discord.Message):
        return resolved
    cached = getattr(ref, "cached_message", None)
    if isinstance(cached, discord.Message):
        return cached
    channel = getattr(message, "channel", None)
    if channel is None:
        return None
    try:
        return await channel.fetch_message(ref.message_id)
    except Exception:
        return None


async def is_reply_to_hailee(message, bot_user_id) -> bool:
    """True when `message` is a Discord Reply to the bot's own message.

    The caller (bot.py on_message) additionally requires non-empty content,
    so sticker-only replies (blank content, no attachments) stay ignored
    while unicode-emoji replies (non-empty text) trigger Hailee.
    """
    if bot_user_id is None:
        return False
    referenced = await _fetch_referenced_message(message)
    if referenced is None:
        return False
    return getattr(referenced.author, "id", None) == bot_user_id


def _format_reply_prefix(referenced) -> str:
    """Format the [Replying to ...] quote for an already-fetched target."""
    if referenced is None:
        return ""
    quoted = clean_message(getattr(referenced, "content", "") or "").strip()
    if not quoted:
        if getattr(referenced, "attachments", None):
            try:
                names = ", ".join(att.filename for att in referenced.attachments)
                quoted = f"[sent media: {names}]"
            except Exception:
                return ""
        else:
            return ""
    if len(quoted) > 400:
        quoted = quoted[:397] + "..."
    try:
        who = referenced.author.display_name
    except Exception:
        who = "someone"
    return f'[Replying to {who}: "{quoted}"]\n\n'


async def _reply_context_prefix(message) -> str:
    """Explicit quote of the replied-to message for the prompt.

    History builders already show recent channel text, but the delta path
    deliberately skips bot messages and the 10-message fresh history can
    miss an older quoted message, so quote the target directly whenever
    the user used Discord's Reply button. Always injects (no "is it the
    most recent message?" check) — one fetch, bounded to ~400 chars.
    """
    referenced = await _fetch_referenced_message(message)
    return _format_reply_prefix(referenced)


def _part_type_from_mime(mime_type):
    mime_type = (mime_type or "").lower()
    if mime_type.startswith("image/"):
        return "image"
    if mime_type.startswith("video/"):
        return "video"
    if mime_type.startswith("audio/"):
        return "audio"
    return "document"


def _convert_input_for_interactions_api(input_data):
    if isinstance(input_data, str):
        input_data = [input_data]
    elif not isinstance(input_data, list):
        input_data = [input_data]

    converted_input = []
    for part in input_data:
        if isinstance(part, str):
            if part.strip():
                converted_input.append({"type": "text", "text": part})
            continue

        text = getattr(part, "text", None)
        if text is not None:
            if str(text).strip():
                converted_input.append({"type": "text", "text": text})
            continue

        inline_data = getattr(part, "inline_data", None)
        if inline_data is not None:
            mime_type = getattr(inline_data, "mime_type", None)
            data = getattr(inline_data, "data", None)
            if isinstance(data, bytes):
                data = base64.b64encode(data).decode("utf-8")
            converted_input.append({
                "type": _part_type_from_mime(mime_type),
                "data": data,
                "mime_type": mime_type,
            })
            continue

        file_data = getattr(part, "file_data", None)
        if file_data is not None:
            mime_type = getattr(file_data, "mime_type", None)
            uri = getattr(file_data, "file_uri", None)
            if not uri:
                continue
            if "youtube.com" in uri or "youtu.be" in uri:
                part_type = "video"
                mime_type = "video/vnd.youtube.yt"
            else:
                part_type = _part_type_from_mime(mime_type)
            converted_input.append({
                "type": part_type,
                "uri": uri,
                "mime_type": mime_type,
            })

    return converted_input


async def _generate_interaction_with_fallback(
    input_text,
    system_instruction=None,
    notify_channel=None,
    interaction_id=None,
    message=None,
    temperature=None,
    thinking_level=None,
    tools=None,
    model_override=None,
):
    """Call the Gemini interactions API, walking the fallback chain in config.GEMINI_MODELS.

    model_override: optional list of model names to use for this call only. Used by
    commands that want a stronger model than the default chain without mutating the
    shared config.GEMINI_MODELS list while other requests are in flight. When set, a 429 walks
    that list locally and never advances the global current_model_index.
    """
    global current_model_index, rate_limit_first_occurred_at
    _reset_model_index_if_needed()
    debug_info = _ensure_debug_info()
    if debug_info.get("chain") is None:
        debug_info["chain"] = list(model_override) if model_override else list(config.GEMINI_MODELS)

    model_list = list(model_override) if model_override else list(config.GEMINI_MODELS)
    is_pinned = model_override is not None

    model_index = min(current_model_index, len(model_list) - 1)
    # Skip anything still cooling from a recent failure. If the whole chain is cooling,
    # probe anyway rather than refuse to work.
    live_index = _next_live_model_index(model_list, model_index)
    if live_index is None:
        print("[Gemini] All models cooling; probing the chain anyway.")
    elif live_index != model_index:
        print(f"[Gemini] Skipping {model_list[model_index]} "
              f"({MODEL_COOLDOWN_SECONDS}s cooldown after a failure); "
              f"starting with {model_list[live_index]}")
        model_index = live_index

    # One request per model in the chain: saturation is per model, so walking the list
    # is the recovery. retry_delay only applies once the whole chain is saturated.
    max_retries = len(model_list)
    retry_delay = 5
    turn_deadline = time.time() + INTERACTION_TOTAL_TIMEOUT_SECONDS

    current_input = input_text
    last_error = None
    history_rebuilt = False

    generation_config = {}
    if temperature is not None:
        generation_config["temperature"] = temperature
    if thinking_level is not None:
        generation_config["thinking_level"] = thinking_level

    max_tool_turns = 3

    for attempt in range(max_retries):
        create_kwargs = {
            "model": model_list[model_index],
            "input": _convert_input_for_interactions_api(current_input),
        }

        if system_instruction:
            create_kwargs["system_instruction"] = system_instruction
        if interaction_id:
            create_kwargs["previous_interaction_id"] = interaction_id
        if generation_config:
            create_kwargs["generation_config"] = generation_config
        if tools:
            create_kwargs["tools"] = tools

        try:
            call_start = time.time()
            model_name = model_list[model_index]
            debug_info["models_tried"].append(model_name)
            debug_info["attempts"] = attempt + 1
            debug_info["provider"] = "gemini"
            remaining = turn_deadline - call_start
            if remaining <= 1:
                raise RuntimeError(
                    f"Gemini ran out of time across {max_retries} model(s). "
                    f"Try again in a moment."
                )
            print(f"[Gemini] Requesting {model_name}... "
                  f"(attempt {attempt + 1}/{max_retries}, {remaining:.0f}s of budget left)")
            res = await asyncio.wait_for(
                client.aio.interactions.create(**create_kwargs),
                timeout=min(INTERACTION_TIMEOUT_SECONDS, remaining),
            )
            print(
                f"[Gemini] Initial turn completed in {time.time() - call_start:.2f}s "
                f"(status={getattr(res, 'status', None)}, "
                f"steps={len(getattr(res, 'steps', []) or [])})"
            )

            # Capture Turn 0 text before the tool loop overwrites `res`. Until
            # now it was silently discarded, so a meta-summary on the follow-up
            # turn was the only text the user ever saw. Logging step types and
            # excerpts here also settles whether Turn 0 carries text at all
            # (observed steps=3 on every tool turn 2026-11-25).
            earlier_texts = []
            initial_text = _extract_interaction_text_or_none(res)
            if initial_text:
                earlier_texts.append(initial_text)
            print(
                f"[ToolTurn] initial path={'chained' if interaction_id else 'fresh'} "
                f"model={model_name} status={getattr(res, 'status', None)} "
                f"steps={_step_types(res)} text={_text_excerpt(initial_text)!r}"
            )

            for turn_i in range(max_tool_turns):
                tool_results = _execute_tool_calls_from_response(res)
                if not tool_results:
                    break

                followup_kwargs = {
                    "model": model_list[model_index],
                    "input": tool_results,
                    "previous_interaction_id": res.id,
                }
                if system_instruction:
                    followup_kwargs["system_instruction"] = system_instruction
                if generation_config:
                    followup_kwargs["generation_config"] = generation_config
                if tools:
                    followup_kwargs["tools"] = tools

                tool_start = time.time()
                tool_remaining = turn_deadline - tool_start
                if tool_remaining <= 1:
                    raise RuntimeError(
                        "Gemini ran out of time during the tool loop. Try again shortly."
                    )
                print(
                    f"[Gemini] Sending tool results (turn {turn_i + 1})... "
                    f"tools={[r.get('name') for r in tool_results]}"
                )
                res = await asyncio.wait_for(
                    client.aio.interactions.create(**followup_kwargs),
                    timeout=min(INTERACTION_TIMEOUT_SECONDS, tool_remaining),
                )
                print(
                    f"[Gemini] Tool turn {turn_i + 1} completed in "
                    f"{time.time() - tool_start:.2f}s "
                    f"(status={getattr(res, 'status', None)})"
                )
                tool_turn_text = _extract_interaction_text_or_none(res)
                print(
                    f"[ToolTurn] tool_turn {turn_i + 1} "
                    f"status={getattr(res, 'status', None)} "
                    f"steps={_step_types(res)} text={_text_excerpt(tool_turn_text)!r} "
                    f"meta={_looks_like_tool_meta_summary(tool_turn_text)}"
                )
                if tool_turn_text:
                    break

            if getattr(res, "status", None) == "requires_action" and not _extract_interaction_text_or_none(res):
                print(
                    "[Gemini] Interaction still requires_action after the tool loop; "
                    "returning an empty reply instead of retrying forever."
                )

            # Choose the user-visible text. The tool follow-up above always ran
            # (tools executed, function_result sent, interaction closed), so
            # swapping the text here cannot lose a tool call -- it only stops a
            # meta-summary from reaching Discord when an earlier turn already
            # produced an in-character reply. The final response id is still
            # the one callers cache; see _generate_gemini_reply for the
            # cache-clear on meta turns.
            final_text = _extract_interaction_text_or_none(res)
            chosen_text = _pick_reply_text(final_text, earlier_texts)
            final_was_meta = _looks_like_tool_meta_summary(final_text)
            used_earlier_text = bool(chosen_text and chosen_text != final_text)
            repaired = False
            if final_was_meta and not used_earlier_text:
                # On some models Turn 0 is
                # thought + function_call with no text, so the earlier-text
                # fallback above has nothing to fall back to. Do ONE repair
                # turn chained on this interaction, with NO tools -- the tools
                # already executed, and re-running them would double-adjust
                # points. If the repair produces a clean in-character reply,
                # adopt its response: its id now ends the thread with good
                # text, so callers should cache it (final_was_meta cleared).
                # If the repair fails or is meta again, keep the original and
                # let the caller clear the cache.
                repair_remaining = turn_deadline - time.time()
                if repair_remaining > INTERACTION_MIN_RETRY_BUDGET_SECONDS:
                    try:
                        print("[ToolTurn] final turn was meta-summary and no earlier "
                              "text available; attempting repair turn (no tools)...")
                        repair_kwargs = {
                            "model": model_list[model_index],
                            "input": _convert_input_for_interactions_api(
                                "[System: Your last response was a meta-summary about a "
                                "tool call instead of a reply. Reply again in character, "
                                "directly answering the original message. Do not mention "
                                "tools, points, or adjusting anything.]"
                            ),
                            "previous_interaction_id": res.id,
                        }
                        if system_instruction:
                            repair_kwargs["system_instruction"] = system_instruction
                        if generation_config:
                            repair_kwargs["generation_config"] = generation_config
                        repair_res = await asyncio.wait_for(
                            client.aio.interactions.create(**repair_kwargs),
                            timeout=min(INTERACTION_TIMEOUT_SECONDS, repair_remaining),
                        )
                        repair_text = _extract_interaction_text_or_none(repair_res)
                        print(
                            f"[ToolTurn] repair_turn status={getattr(repair_res, 'status', None)} "
                            f"steps={_step_types(repair_res)} "
                            f"text={_text_excerpt(repair_text)!r} "
                            f"meta={_looks_like_tool_meta_summary(repair_text)}"
                        )
                        if repair_text and not _looks_like_tool_meta_summary(repair_text):
                            res = repair_res
                            chosen_text = repair_text
                            final_was_meta = False
                            repaired = True
                            debug_info.setdefault("recoveries", []).append(
                                "repair turn after meta-summary")
                        else:
                            print("[ToolTurn] repair turn did not produce a clean "
                                  "reply; keeping original text")
                    except Exception as repair_exc:
                        print(f"[ToolTurn] repair turn failed "
                              f"({type(repair_exc).__name__}: {str(repair_exc)[:120]}); "
                              f"keeping original text")
                else:
                    print("[ToolTurn] no budget left for a repair turn; "
                          "keeping original text")
            if final_was_meta or used_earlier_text or repaired:
                print(
                    f"[ToolTurn] final_text_was_meta={final_was_meta} "
                    f"used_earlier_text={used_earlier_text} repaired={repaired} "
                    f"final={_text_excerpt(final_text)!r} "
                    f"chosen={_text_excerpt(chosen_text)!r}"
                )
            try:
                res._hailee_reply_text = chosen_text
                res._hailee_final_was_meta = final_was_meta
                res._hailee_used_earlier_text = used_earlier_text
                res._hailee_repaired = repaired
            except Exception:
                pass

            debug_info["successful_model"] = model_name
            debug_info["elapsed"] = time.time() - float(debug_info.get("started_at") or call_start)
            debug_info["outcomes"].append("OK")
            try:
                res._hailee_debug = debug_info
            except Exception:
                pass
            _publish_debug(debug_info)
            return res

        except asyncio.TimeoutError:
            # wait_for cancels the underlying httpx request here because the call runs on
            # the async transport, so nothing is left holding a socket or a thread.
            last_error = RuntimeError("request timed out")
            debug_info["outcomes"].append("timeout")
            debug_info["last_error"] = "request timed out"
            debug_info["elapsed"] = time.time() - float(debug_info.get("started_at") or call_start)
            failed_model = model_list[model_index]
            _mark_model_cooling(failed_model)
            next_index = _next_live_model_index(model_list, model_index + 1)
            if next_index is not None and \
                    (turn_deadline - time.time()) > INTERACTION_MIN_RETRY_BUDGET_SECONDS:
                model_index = next_index
                print(f"[Gemini] {failed_model} timed out after "
                      f"{time.time() - call_start:.0f}s; swapping to "
                      f"{model_list[model_index]} with "
                      f"{turn_deadline - time.time():.0f}s left")
                continue
            print(
                f"[Gemini] {model_list[model_index]} timed out after "
                f"{time.time() - call_start:.0f}s (cap {INTERACTION_TIMEOUT_SECONDS}s per "
                f"request, {max(turn_deadline - time.time(), 0):.0f}s of turn budget left)."
            )
            err = RuntimeError(
                "Gemini took too long to answer that one. Try again in a moment."
            )
            _attach_debug_to_error(err, debug_info)
            raise err

        except TRANSPORT_ERROR_TYPES as exc:
            # No HTTP status at all: the request hung or the connection dropped. On a
            # saturated model that is the same problem as a 503, so keep walking the
            # chain with whatever budget is left instead of failing the turn.
            last_error = exc
            debug_info["outcomes"].append(type(exc).__name__)
            debug_info["last_error"] = f"{type(exc).__name__}: {str(exc)[:140]}"
            debug_info["elapsed"] = time.time() - float(debug_info.get("started_at") or call_start)
            failed_model = model_list[model_index]
            _mark_model_cooling(failed_model)
            next_index = _next_live_model_index(model_list, model_index + 1)
            if next_index is not None and \
                    (turn_deadline - time.time()) > INTERACTION_MIN_RETRY_BUDGET_SECONDS:
                model_index = next_index
                print(f"[Gemini] {failed_model} never answered ({type(exc).__name__}); "
                      f"swapping to {model_list[model_index]}")
                continue
            print(f"[Gemini] {failed_model} never answered ({type(exc).__name__}: "
                  f"{str(exc)[:120]}) and there is no model or budget left to try.")
            _attach_debug_to_error(exc, debug_info)
            raise

        except API_ERROR_TYPES as e:
            last_error = e
            error_code = api_error_status(e)
            debug_info["outcomes"].append(f"HTTP {error_code}" if error_code else type(e).__name__)
            debug_info["last_error"] = f"{type(e).__name__}: {str(e)[:140]}"
            debug_info["elapsed"] = time.time() - float(debug_info.get("started_at") or time.time())
            failed_model = model_list[model_index]

            if error_code == 400 or "not found" in str(e).lower():
                if message is None or history_rebuilt:
                    print(f"[Gemini] {failed_model} rejected the request "
                          f"(HTTP {error_code}): {str(e)[:200]}")
                    _attach_debug_to_error(e, debug_info)
                    raise
                guild_id = message.guild.id if getattr(message, "guild", None) else None
                if getattr(message, "channel", None):
                    interaction_cache.clear_interaction(guild_id, message.channel.id)
                history_rebuilt = True
                current_input = await _build_conversation_history_from_discord(message)
                interaction_id = None
                debug_info["recoveries"].append(f"history rebuilt after HTTP {error_code}")
                continue

            # A chained turn can also come back 403/404 when the stored interaction aged
            # out or a file it referenced expired (Files API uploads live ~2 days, while
            # free-tier interactions last 1 day, so the interaction usually goes first).
            # Same recovery as a 400: drop the thread and replay channel history.
            if error_code in (403, 404) and interaction_id:
                if message is None or history_rebuilt:
                    print(f"[Gemini] thread {str(interaction_id)[:24]}... is not usable "
                          f"(HTTP {error_code}): {str(e)[:160]}")
                    _attach_debug_to_error(e, debug_info)
                    raise
                print(f"[Gemini] Interaction {str(interaction_id)[:24]}... is gone "
                      f"(HTTP {error_code}); rebuilding context from channel history")
                guild_id = message.guild.id if getattr(message, "guild", None) else None
                if getattr(message, "channel", None):
                    interaction_cache.clear_interaction(guild_id, message.channel.id)
                history_rebuilt = True
                current_input = await _build_conversation_history_from_discord(message)
                interaction_id = None
                debug_info["recoveries"].append(f"thread expired (HTTP {error_code}); rebuilt")
                continue

            if is_retryable_model_status(error_code):
                if error_code == 429 and rate_limit_first_occurred_at is None:
                    rate_limit_first_occurred_at = time.time()
                # A daily free-tier cap does not clear in two minutes, so park that
                # model longer than a transient 5xx.
                _mark_model_cooling(
                    failed_model,
                    MODEL_COOLDOWN_RATE_LIMIT_SECONDS if error_code == 429
                    else MODEL_COOLDOWN_SECONDS)

                next_index = _next_live_model_index(model_list, model_index + 1)
                if next_index is not None:
                    # A busy model is not a bad request. Moving on costs one call and
                    # stops the same media payload being re-uploaded to a model that
                    # already said it cannot serve it.
                    model_index = next_index
                    if error_code == 429 and not is_pinned:
                        current_model_index = next_index
                    print(f"[Gemini] {failed_model} returned HTTP {error_code}; "
                          f"swapping to {model_list[model_index]}")
                    debug_info["recoveries"].append(f"swapped to {_short_model_name(model_list[model_index])} after HTTP {error_code}")
                    continue

                if attempt < max_retries - 1:
                    print(f"[Gemini] {failed_model} returned HTTP {error_code} and the "
                          f"model chain is exhausted; waiting {retry_delay}s")
                    await asyncio.sleep(retry_delay)
                    continue
                print(f"[Gemini] Every model in the chain returned HTTP {error_code}.")
                _attach_debug_to_error(e, debug_info)
                raise

            print(f"[Gemini] {failed_model} failed with HTTP {error_code}: {str(e)[:200]}")
            _attach_debug_to_error(e, debug_info)
            raise

        except Exception as exc:
            # Anything unexpected (transport resets, SDK internals, response parsing).
            # Always named here: the previous silent fall-through is why this incident
            # took two machines to trace.
            print(f"[Gemini] Request failed: {type(exc).__name__}: {exc}")
            debug_info["outcomes"].append(type(exc).__name__)
            debug_info["last_error"] = f"{type(exc).__name__}: {str(exc)[:140]}"
            _attach_debug_to_error(exc, debug_info)
            raise

    if last_error is not None:
        _attach_debug_to_error(last_error, debug_info)
        raise last_error

    err = RuntimeError("Gemini interaction generation failed.")
    _attach_debug_to_error(err, debug_info)
    raise err


def iter_gemini_model_names():
    for model in client.models.list():
        yield model.name


def _get_video_duration_seconds(file_path):
    try:
        probe = ffmpeg.probe(file_path)
        format_info = probe.get("format", {})
        duration_str = format_info.get("duration")
        if duration_str is not None:
            return float(duration_str)
        for stream in probe.get("streams", []):
            if stream.get("codec_type") == "video" and "duration" in stream:
                return float(stream["duration"])
        raise ValueError("Unable to determine video duration from probe.")
    except ffmpeg.Error as e:
        stderr = (e.stderr or b"").decode("utf-8", errors="replace")
        raise ValueError(f"Unable to probe video file: {stderr}") from e
    except Exception as e:
        raise ValueError(f"Unable to determine video duration: {e}") from e


def _normalize_video_mime_type(content_type, filename):
    mime_type = (content_type or "").split(";", 1)[0].strip().lower()
    extension = os.path.splitext(filename or "")[1].lower()
    if mime_type == "video/quicktime" or extension == ".mov":
        return "video/mov"
    supported_mime_types = {
        "video/mp4", "video/mpeg", "video/mpg", "video/mov",
        "video/avi", "video/x-flv", "video/webm", "video/wmv", "video/3gpp",
    }
    if mime_type in supported_mime_types:
        return mime_type
    if extension == ".mp4":
        return "video/mp4"
    if extension in (".mpeg", ".mpg"):
        return "video/mpeg"
    if extension == ".avi":
        return "video/avi"
    if extension == ".flv":
        return "video/x-flv"
    if extension == ".webm":
        return "video/webm"
    if extension == ".wmv":
        return "video/wmv"
    if extension in (".3gp", ".3gpp"):
        return "video/3gpp"
    return "video/mp4"


def _extract_audio_bytes(file_path):
    with tempfile.NamedTemporaryFile(delete=False, suffix=".wav") as temp_audio_file:
        temp_audio_path = temp_audio_file.name

    try:
        ffmpeg.input(file_path).output(
            temp_audio_path,
            format="wav",
            acodec="pcm_s16le",
            ac=1,
            ar="16000",
        ).run(overwrite_output=True, capture_stdout=True, capture_stderr=True)

        with open(temp_audio_path, "rb") as audio_file:
            return audio_file.read()
    except ffmpeg.Error as e:
        stderr = (e.stderr or b"").decode("utf-8", errors="replace").lower()
        no_audio_markers = ("does not contain any stream", "stream map", "matches no streams", "audio:0", "no audio")
        if any(marker in stderr for marker in no_audio_markers):
            return None
        raise ValueError("Unable to extract audio from the video.") from e
    finally:
        try:
            os.remove(temp_audio_path)
        except OSError:
            pass


def _file_state_name(file_resource) -> str:
    """Files API state as a plain string, tolerant of enum or str across SDK versions."""
    state = getattr(file_resource, "state", None)
    return str(getattr(state, "name", state) or "").upper()


async def _upload_video_to_files(temp_path, mime_type):
    """Upload a video and wait until it is ACTIVE. Returns (part, file_name) or (None, None).

    Caller may fall back to inline base64 for smaller clips when Files API is unavailable.
    """
    try:
        t_upload = time.time()
        uploaded = await client.aio.files.upload(
            file=temp_path,
            config=types.UploadFileConfig(mime_type=mime_type),
        )
        print(f"[Files] Uploaded {uploaded.name} in {time.time() - t_upload:.2f}s "
              f"(state={_file_state_name(uploaded)})")

        deadline = time.time() + VIDEO_FILES_POLL_SECONDS
        while _file_state_name(uploaded) not in ("ACTIVE", "FAILED"):
            if time.time() > deadline:
                print(f"[Files] {uploaded.name} still processing after "
                      f"{VIDEO_FILES_POLL_SECONDS}s")
                await _delete_remote_file(uploaded.name)
                return None, None
            await asyncio.sleep(2)
            uploaded = await client.aio.files.get(name=uploaded.name)

        if _file_state_name(uploaded) != "ACTIVE":
            print(f"[Files] {uploaded.name} failed: {getattr(uploaded, 'error', None)}")
            await _delete_remote_file(uploaded.name)
            return None, None

        print(f"[Files] {uploaded.name} ACTIVE after {time.time() - t_upload:.2f}s "
              f"(expires {getattr(uploaded, 'expiration_time', None)})")
        return types.Part.from_uri(file_uri=uploaded.uri, mime_type=mime_type), uploaded.name

    except Exception as exc:
        print(f"[Files] Upload failed: {type(exc).__name__}: {exc}")
        return None, None


async def _delete_remote_file(name):
    """Free the slot immediately: free tier caps Files storage at 2GB per project."""
    if not name:
        return
    try:
        await client.aio.files.delete(name=name)
        print(f"[Files] Deleted {name}")
    except Exception as exc:
        print(f"[Files] Could not delete {name}: {type(exc).__name__}: {exc}")


# context_key -> {"file_name", "uri", "mime_type", "interaction_id", "stored_at"}
# Retention bookkeeping for videos uploaded to the Files API.
#
# Two measurements shaped this. A stored interaction keeps working as a memory of the clip
# (a follow-up sending only previous_interaction_id re-read it and quoted the caption), but
# it re-reads the *file* at turn time: deleting the upload made that very next chained turn
# fail with 403 "You do not have permission to access the File ... or it may not exist". So
# the file has to outlive the turn, and the next video in the same channel has to replace
# it rather than pile up, because free-tier Files storage is 2GB for the whole project.
_video_memory: dict = {}


def _video_key(message):
    guild = getattr(message, "guild", None)
    channel = getattr(message, "channel", None)
    if channel is None:
        return None
    return (guild.id if guild else None, channel.id)


async def _remember_video(context_key, file_name, video_part, interaction_id=None):
    """Keep this upload so follow-ups can re-read it, dropping the one it replaces."""
    if not context_key or not file_name:
        return

    previous = _video_memory.get(context_key)
    if previous and previous.get("file_name") and previous["file_name"] != file_name:
        # Its thread is superseded, so those bytes are pure quota now.
        await _delete_remote_file(previous["file_name"])

    _video_memory[context_key] = {
        "file_name": file_name,
        "uri": getattr(getattr(video_part, "file_data", None), "file_uri", None),
        "mime_type": getattr(getattr(video_part, "file_data", None), "mime_type", None),
        "interaction_id": interaction_id,
        "stored_at": time.time(),
    }
    print(f"[Video] Keeping {file_name} in Files storage so follow-ups about this clip "
          "can still re-read it")


def _remembered_video(context_key):
    """The video this channel can still re-reference, or None if nothing usable."""
    entry = _video_memory.get(context_key) if context_key else None
    if not entry:
        return None
    if time.time() - entry["stored_at"] > VIDEO_REMEMBER_SECONDS:
        _video_memory.pop(context_key, None)
        return None
    return entry


def _adopt_video_thread(message, response):
    """Point the channel at the video turn so the next text message chains onto it.

    _generate_gemini_reply reads its thread id from interaction_cache, so storing it here
    is all it takes for follow-up questions to be answered against the clip instead of
    starting a blank interaction. No await: set_interaction is synchronous.
    """
    interaction_id = getattr(response, "id", None)
    channel = getattr(message, "channel", None) if message is not None else None
    if not interaction_id or channel is None:
        return
    if getattr(response, "_hailee_final_was_meta", False):
        # Same contagion guard as the text path: do not point the channel at a
        # thread whose final turn was a tool meta-summary.
        print("[ToolTurn] not adopting video thread after meta-summary turn")
        return
    guild = getattr(message, "guild", None)
    interaction_cache.set_interaction(guild.id if guild else None, channel.id,
                                      interaction_id, message.id)


async def ai_gen_text_response_video(attachment, message_content=None, user_id=None,
                                    author_name=None, message=None):
    debug_info = _begin_debug_capture()
    context_key = _video_key(message) if message is not None else None

    t_start = time.time()
    suffix = os.path.splitext(attachment.filename)[1] or ".mp4"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
        temp_path = temp_file.name

    remote_file_name = None
    try:
        await attachment.save(temp_path)
        raw_size = os.path.getsize(temp_path)
        file_size_kb = raw_size / 1024
        print(f"[Video] Saved {attachment.filename} ({file_size_kb:.1f} KB) in {time.time() - t_start:.2f}s")

        t_probe = time.time()
        try:
            duration_seconds = await asyncio.to_thread(_get_video_duration_seconds, temp_path)
            print(f"[Video] Probed duration ({duration_seconds:.1f}s) in {time.time() - t_probe:.2f}s")
        except Exception as exc:
            duration_seconds = None
            print(f"[Video] Could not probe duration ({exc}); continuing anyway")

        mime_type = _normalize_video_mime_type(attachment.content_type, attachment.filename)
        debug_info["file_size_bytes"] = raw_size
        debug_info["duration_seconds"] = duration_seconds

        video_part = None
        t_upload = time.time()
        if raw_size > VIDEO_FILES_API_THRESHOLD_BYTES:
            # Referencing an uploaded file keeps retries cheap: a fallback model swap or
            # a 5xx retry no longer re-uploads ~1.33x the raw size in base64.
            video_part, remote_file_name = await _upload_video_to_files(temp_path, mime_type)

        if video_part is None:
            if raw_size > MAX_INLINE_VIDEO_FALLBACK_BYTES:
                raise ValueError(
                    "Couldn't upload this video to the Gemini Files API in time, "
                    "and it's too large to send inline. Try again in a moment."
                )
            with open(temp_path, "rb") as f:
                video_bytes = f.read()
            video_part = types.Part.from_bytes(data=video_bytes, mime_type=mime_type)
            debug_info["delivery"] = "inline"
        else:
            debug_info["delivery"] = "files"
            debug_info["upload_seconds"] = time.time() - t_upload

        # The video container already carries its audio track and Gemini ingests it: two
        # A/B runs on the same clip showed "video only" describing the music correctly and
        # quoting the caption, same as the version with a separate wav part. Sending the
        # decoded wav too only added ~400 KiB of base64 and duplicate audio tokens.
        input_parts = [
            video_part,
            types.Part.from_text(text=message_content or "")
        ]
        media_instruction = (
            "Use both the visual and audio tracks of the video."
        )

        sys_prompt = (
            buddy_system.build_system_prompt(user_id, display_name=author_name or "", include_tools=bool(user_id))
            if user_id else personalities.BASE
        )

        t_ai = time.time()
        try:
            response = await _generate_interaction_with_fallback(
                input_text=input_parts,
                system_instruction=(
                    f"{sys_prompt}\n"
                    "Task: Describe this video briefly and react to it. "
                    "If there is any message content attached to the video, consider that context in your response. "
                    f"{media_instruction}"
                ),
                interaction_id=None,
                tools=TOOLS_SCHEMA if user_id else None,
            )
        except Exception as exc:
            # A video + tool continuation has been observed to stall server-side.
            # Bail out with something in character instead of freezing the bot.
            print(f"[Video] Gemini did not finish the video turn: {type(exc).__name__}: {exc}")
            _attach_debug_to_error(exc, debug_info)
            canned = "ugh, that video buffered my brain for a second. say something and I'll catch up."
            return append_debug_footer(canned, dict(debug_info), exc)
        print(f"[Video] AI generation took {time.time() - t_ai:.2f}s (Total turnaround: {time.time() - t_start:.2f}s)")
        if remote_file_name and getattr(video_part, "file_data", None) is not None:
            # Hand the upload to the per-channel memory instead of deleting it, and leave
            # this turn's interaction id where the text path looks it up. The next plain
            # message in the channel chains onto the clip, so "what did the caption say?"
            # works without anyone re-uploading.
            await _remember_video(context_key, remote_file_name, video_part,
                                  getattr(response, "id", None))
            remote_file_name = None
            _adopt_video_thread(message, response)
    finally:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        if remote_file_name:
            await _delete_remote_file(remote_file_name)

    return append_debug_footer(_extract_interaction_text(response), dict(debug_info))


async def ai_gen_text_response_youtube(message_content=None, user_id=None, author_name=None):
    debug_info = _begin_debug_capture()
    debug_info["delivery"] = "youtube"
    if not message_content:
        return ""

    youtube_url_pattern = re.compile(r"https?://(?:www\.)?(?:youtube\.com/watch\?v=[\w-]+|youtu\.be/[\w-]+)")
    match = youtube_url_pattern.search(message_content)
    if not match:
        return ""

    url = match.group(0)
    context_text = youtube_url_pattern.sub("", message_content).strip()
    prompt_text = context_text or "Please summarize the video in 3 sentences."
    if context_text:
        prompt_text = f"{context_text}\nPlease summarize the video in 3 sentences."

    sys_prompt = (
        buddy_system.build_system_prompt(user_id, display_name=author_name or "", include_tools=bool(user_id))
        if user_id else personalities.BASE
    )

    response = await _generate_interaction_with_fallback(
        input_text=[
            types.Part(file_data=types.FileData(file_uri=url)),
            types.Part(text=prompt_text)
        ],
        system_instruction=(
            f"{sys_prompt}\n"
            "Task: Summarize the linked YouTube video. If there is accompanying text, use it as context."
        ),
        interaction_id=None,
        tools=TOOLS_SCHEMA if user_id else None,
    )

    return append_debug_footer(_extract_interaction_text(response), dict(debug_info))


async def ai_gen_text_response_image(attachment, message_content=None, user_id=None, author_name=None, message=None):
    debug_info = _begin_debug_capture()
    image_bytes = await attachment.read()
    debug_info["file_size_bytes"] = len(image_bytes)
    debug_info["delivery"] = "inline"
    sys_prompt = (
        buddy_system.build_system_prompt(user_id, display_name=author_name or "", include_tools=bool(user_id))
        if user_id else personalities.BASE
    )

    system_rules = f"""{sys_prompt}
Task: Describe this image briefly and give a reaction to it. If there is any message content attached to the image, consider that in your reaction.
Boundaries:
If the image is sexually explicit, say so plainly and decline to describe it in detail.
Do not identify, name, or make assumptions about real people in the image."""

    response = await _generate_interaction_with_fallback(
        input_text=[
            types.Part.from_bytes(data=image_bytes, mime_type=attachment.content_type or "image/png"),
            types.Part.from_text(text=message_content or "")
        ],
        system_instruction=system_rules,
        interaction_id=None,
        tools=TOOLS_SCHEMA if user_id else None,
    )

    return append_debug_footer(_extract_interaction_text(response), dict(debug_info))


async def _generate_gemini_reply(message: discord.Message) -> str:
    channel = message.channel
    guild = message.guild
    guild_id = guild.id if guild else None
    author_name = message.author.display_name
    author_id = str(message.author.id)
    new_message = clean_message(message.content)
    reply_prefix = await _reply_context_prefix(message)
    if reply_prefix and new_message:
        new_message = f"{reply_prefix}{new_message}".strip()

    prev_interaction_id, last_msg_id = interaction_cache.get_interaction(guild_id, channel.id)
    base_user_prompt = buddy_system.build_system_prompt(author_id, author_name, include_tools=True)

    system_instruction = f"""{base_user_prompt}
    Your Behavior:
    You receive messages with a discord username attached for context, respond directly to the user's message without echoing names or formatting headers.
    Prioritize responding to the most recent messages in the conversation, but you can use older messages for context.
    Keep it relatively short, no more than 4 sentences per response."""

    interaction_to_use = None
    input_text = ""

    # Reply anchoring: a reply to a message older than the one Hailee last
    # answered jumps back in time. Chaining onto the live thread would answer
    # in the wrong context, so anchor history at the target instead (the
    # builder does the fetching) and run this turn stateless. Replies to the
    # latest message (referenced.id >= last_msg_id) keep chaining -- the
    # thread already contains the target and Hailee's answer to it.
    referenced = await _fetch_referenced_message(message)
    use_anchor = referenced is not None and (
        not last_msg_id or referenced.id < last_msg_id
    )
    anchored_reply = False

    if use_anchor:
        anchored_reply = True
        interaction_to_use = None
        input_text = await _build_conversation_history_from_discord(message)
        print(f"[AnchoredReply] reply to old message {referenced.id} "
              f"(last answered {last_msg_id}); answering from anchored "
              f"history, live thread left intact")
    elif prev_interaction_id and last_msg_id:
        delta = await _build_delta_history_from_discord(channel, last_msg_id, message.id)
        delta_count = len(delta)

        if delta_count == 0:
            interaction_to_use = prev_interaction_id
            input_text = f"{author_name}: {new_message}"
        elif 1 <= delta_count <= 25:
            interaction_to_use = prev_interaction_id
            delta_str = "\n".join(delta)
            input_text = f"[Chat history since your last response]:\n{delta_str}\n\n{author_name}: {new_message}"
        else:
            interaction_cache.clear_interaction(guild_id, channel.id)
            interaction_to_use = None
            input_text = await _build_conversation_history_from_discord(message)
    else:
        input_text = await _build_conversation_history_from_discord(message)

    try:
        response = await _generate_interaction_with_fallback(
            input_text=input_text,
            system_instruction=system_instruction,
            notify_channel=channel,
            interaction_id=interaction_to_use,
            message=message,
            thinking_level="high",
            tools=TOOLS_SCHEMA,
        )

        if anchored_reply:
            # Deliberately do not overwrite the live thread with this fresh
            # anchored interaction, and do not clear it on a meta turn either:
            # the live thread is still the channel's current conversation.
            # The anchored exchange stays visible to the next live turn via
            # the delta builder, which now includes later bot messages.
            print("[AnchoredReply] leaving cached interaction intact")
        elif hasattr(response, "id") and response.id:
            if getattr(response, "_hailee_final_was_meta", False):
                # The final turn narrated the tool call instead of answering.
                # Even though the user sees an earlier in-character text (or
                # the meta text itself), chaining the next turn onto this
                # thread would seed it with that meta-summary as Hailee's last
                # word. Drop the thread so the next turn rebuilds from the
                # Discord history, which holds the in-character reply.
                interaction_cache.clear_interaction(guild_id, channel.id)
                print("[ToolTurn] cleared cached interaction after meta-summary turn")
            else:
                interaction_cache.set_interaction(guild_id, channel.id, response.id, message.id)

        reply_text = _extract_interaction_text(response)
        return reply_text
    except Exception as e:
        if "prohibited" in str(e).lower() or "sensitive" in str(e).lower():
            return "Whatever you just said was too unhinged even for me."
        raise e


async def _generate_engine_reply(message, provider: str) -> str:
    """Answer with an OpenAI-compatible engine, tools included.

    Unlike the Gemini path this engine is stateless, so the recent channel history is
    replayed. Tools run through the same TOOL_MAP, which means buddy points, memories
    and relationship changes keep working when the primary engine is not Gemini.
    """
    author_id = str(message.author.id)
    author_name = message.author.display_name
    buddy_system.record_activity(author_id)
    # The builder anchors at the replied-to message when there is one and
    # already includes the [Replying to ...] quote in the current line, so
    # no extra prefix prepend here (that would duplicate the quote).
    history_text = await _build_conversation_history_from_discord(message)

    base_user_prompt = buddy_system.build_system_prompt(
        author_id, author_name, include_tools=True
    )
    system_instruction = f"""{base_user_prompt}
    Your Behavior:
    You receive messages with a discord username attached for context, respond directly to the user's message without echoing names or formatting headers.
    Prioritize responding to the most recent messages in the conversation, but you can use older messages for context.
    Keep it relatively short, no more than 4 sentences per response."""

    result = await engines.chat_with_tools(
        provider=provider,
        model=engines.active_model(provider) or None,
        messages=[
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": history_text},
        ],
        tools_schema=TOOLS_SCHEMA,
        tool_map=TOOL_MAP,
    )

    text = (result.get("text") or "").strip()
    if not text:
        raise engines.EngineError(provider, "produced an empty reply")

    try:
        info = _ensure_debug_info()
        info["provider"] = provider
        info["successful_model"] = result.get("model") or engines.active_model(provider) or provider
        info["tool_calls"] = result.get("tool_calls", 0)
        info["attempts"] = 1
        info["elapsed"] = time.time() - float(info.get("started_at") or time.time())
    except Exception:
        pass
    print(
        f"[Engine] {provider} ({result.get('model')}) answered "
        f"with {result.get('tool_calls', 0)} tool call(s)"
    )
    return text


async def generate_ai_reply(message: discord.Message, engine_override: Optional[str] = None) -> str:
    """Reply to a message.

    engine_override:
        None          Gemini only. This is what auto-chat uses, so switching engines
                      never changes behaviour in the background channels.
        "primary"     Whatever /setmodel selected, with a silent, logged fallback.
        "gemini"/"openrouter"/"local"  Force one engine (used by !hailee2).
    """
    debug_info = _begin_debug_capture()
    if engine_override:
        provider = (
            engines.get_primary_provider()
            if engine_override == "primary"
            else engine_override
        )
        if provider != "gemini":
            try:
                engine_text = await _generate_engine_reply(message, provider)
                return append_debug_footer(engine_text, dict(debug_info))
            except Exception as exc:
                print(
                    f"[Engine] {provider} failed ({exc}); "
                    "silently falling back to Gemini"
                )
                debug_info["recoveries"].append(f"{provider} failed → gemini")
                debug_info["last_error"] = f"{type(exc).__name__}: {str(exc)[:140]}"
                debug_info["provider"] = provider
    try:
        gemini_text = await _generate_gemini_reply(message)
        return append_debug_footer(gemini_text, dict(debug_info))
    except Exception as exc:
        _attach_debug_to_error(exc, debug_info)
        if engines.is_debug_enabled():
            base = f"{config.BOT_NAME} hit an error processing that. See the 🔧 line below."
            return append_debug_footer(base, dict(debug_info), exc)
        raise


class GeminiAudioSource(discord.AudioSource):
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data):
        self.buffer.extend(data)

    def read(self):
        if len(self.buffer) < 960:
            return b"\x00" * 3840

        chunk = bytes(self.buffer[:960])
        del self.buffer[:960]
        try:
            upsampled, _ = audioop.ratecv(chunk, 2, 1, 24000, 48000, None)
            return audioop.tostereo(upsampled, 2, 1, 1)
        except Exception:
            return b"\x00" * 3840


class GeminiVoiceBridge:
    def __init__(self, vc, guild_id, active_map, on_points_updated=None):
        self.vc = vc
        self.guild_id = guild_id
        self.active_map = active_map
        self.on_points_updated = on_points_updated
        self.loop = asyncio.get_running_loop()
        self.text_queue = asyncio.Queue()
        self.outbound_queue = asyncio.Queue()
        self.source = GeminiAudioSource()
        self.response_channel = None
        self.ready = asyncio.Event()
        self.turn_ready = asyncio.Event()
        self.turn_ready.set()
        self.transcript_parts = []
        self.running = True
        self.task = None

    async def wait_until_ready(self):
        await self.ready.wait()

    async def wait_for_turn_ready(self):
        await self.turn_ready.wait()

    def reset_response_state(self):
        self.transcript_parts.clear()

    def append_transcript(self, text):
        text = strip_kaomoji(text)
        if not text:
            return
        if not self.transcript_parts:
            self.transcript_parts.append(text)
            return
        if text[0] in ",.!?;:":
            self.transcript_parts[-1] += text
        else:
            self.transcript_parts.append(text)

    def current_transcript(self):
        return " ".join(self.transcript_parts).strip()

    async def flush_transcript_to_channel(self):
        transcript = self.current_transcript()
        if transcript and self.response_channel:
            await self.response_channel.send(transcript)
        self.reset_response_state()

    def shutdown_bridge(self):
        if not self.running:
            return
        self.running = False
        self.ready.set()
        self.turn_ready.set()
        for queue_obj in (self.text_queue, self.outbound_queue):
            try:
                queue_obj.put_nowait(None)
            except asyncio.QueueFull:
                pass

    def ensure_voice_playing(self):
        if not self.vc or not self.vc.is_connected():
            return
        if self.vc.is_playing():
            if getattr(self.vc, "source", None) is not self.source:
                try:
                    self.vc.source = self.source
                except Exception:
                    self.vc.stop()
                    self.vc.play(self.source)
        else:
            try:
                self.vc.play(self.source)
            except Exception as e:
                print(f">>> Error starting voice playback in guild {self.guild_id}: {e}")

    def cancel(self):
        self.shutdown_bridge()
        if self.vc and self.vc.is_playing() and getattr(self.vc, "source", None) is self.source:
            try:
                self.vc.stop()
            except Exception:
                pass
        if self.task and not self.task.done():
            self.task.cancel()

    async def send_with_timeout(self, session, text: str):
        await asyncio.wait_for(
            session.send_client_content(
                turns=types.Content(
                    role="user",
                    parts=[types.Part.from_text(text=text)],
                ),
                turn_complete=True,
            ),
            timeout=GEMINI_SEND_TIMEOUT,
        )

    async def start(self):
        try:
            async with client.aio.live.connect(model=LIVE_MODEL_ID, config=CONFIG) as session:
                print(f">>> SUCCESS: Connected to {LIVE_MODEL_ID}")
                self.ensure_voice_playing()

                self.ready.set()
                self.turn_ready.set()

                await asyncio.gather(
                    self.send_text_to_gemini(session),
                    self.send_outbound_to_gemini(session),
                    self.receive_from_gemini(session),
                )
        except asyncio.CancelledError:
            print(f">>> Bridge task cancelled for {self.guild_id}")
        except Exception as e:
            print(f">>> Bridge Error in Guild {self.guild_id}: {e}")
        finally:
            self.running = False
            self.ready.set()
            self.turn_ready.set()
            if self.vc and self.vc.is_playing() and getattr(self.vc, "source", None) is self.source:
                try:
                    self.vc.stop()
                except Exception:
                    pass
            if self.active_map.get(self.guild_id) == self:
                del self.active_map[self.guild_id]
            print(f">>> Bridge for {self.guild_id} has terminated.")

    async def send_text_to_gemini(self, session):
        while self.running:
            try:
                item = await self.text_queue.get()
                if item is None or not self.running:
                    break

                if isinstance(item, dict):
                    author_id = item.get("author_id")
                    author_name = item.get("author_name")
                    raw_msg = item.get("message")
                    recent_chat = item.get("recent_chat")

                    # Use compact live context rather than dumping the full prompt
                    live_context = buddy_system.build_live_context(author_id, author_name)

                    chat_history_block = (
                        f"\n[Recent channel chat context]:\n{recent_chat}\n"
                        if recent_chat else ""
                    )

                    text_msg = (
                        f"{live_context}\n"
                        f"{chat_history_block}\n"
                        f"{author_name} says: {raw_msg}"
                    )
                else:
                    text_msg = str(item)

                await self.wait_for_turn_ready()
                self.turn_ready.clear()
                self.reset_response_state()
                print(f"Sending text to Gemini Live: {text_msg[:100]}...")
                self.outbound_queue.put_nowait(text_msg)
            except asyncio.TimeoutError:
                print("Text Sender Error: timed out waiting for bridge to accept text")
                self.shutdown_bridge()
            except Exception as e:
                print(f"Text Sender Error: {e}")
                self.shutdown_bridge()

    async def send_outbound_to_gemini(self, session):
        while self.running:
            try:
                text_msg = await self.outbound_queue.get()
                if text_msg is None or not self.running:
                    break
                await self.send_with_timeout(session, text=text_msg)
            except Exception as e:
                print(f"Gemini Send Error: {e}")
                self.shutdown_bridge()

    async def receive_from_gemini(self, session):
        try:
            while self.running:
                async for response in session.receive():
                    if not self.running:
                        break

                    # 1. Check for Tool Calls from Gemini Live
                    if response.tool_call:
                        function_responses = []
                        points_changed = False

                        for fc in response.tool_call.function_calls:
                            fn_name = fc.name
                            fn_args = fc.args or {}
                            call_id = fc.id

                            result_str = "ok"
                            if fn_name in TOOL_MAP:
                                try:
                                    result_str = TOOL_MAP[fn_name](**fn_args)
                                    if fn_name == "adjust_buddy_points":
                                        points_changed = True
                                except Exception as e:
                                    result_str = f"Error: {e}"

                            # Pass note instructing Gemini Live not to read the tool output aloud
                            function_responses.append(
                                types.FunctionResponse(
                                    id=call_id,
                                    name=fn_name,
                                    response={
                                        "result": result_str,
                                        "instruction": "Internal execution completed. Do not speak this result or reasoning aloud to the user."
                                    }
                                )
                            )

                        # Send the function execution result back across the WebSocket
                        try:
                            await session.send_tool_response(
                                function_responses=function_responses
                            )
                        except Exception as e:
                            print(f"Error sending Live tool response: {e}")

                        # Trigger background role sync if points were modified
                        if points_changed and self.on_points_updated and self.vc and self.vc.guild:
                            asyncio.create_task(self.on_points_updated(self.vc.guild))
                        continue

                    content = response.server_content
                    if not content:
                        continue

                    if content.interrupted:
                        print(">>> Gemini response interrupted")
                        self.source.buffer.clear()
                        await self.flush_transcript_to_channel()
                        self.turn_ready.set()

                    if content.model_turn:
                        for part in content.model_turn.parts:
                            if part.inline_data:
                                self.source.feed(part.inline_data.data)
                                self.ensure_voice_playing()

                    if content.output_transcription and content.output_transcription.text:
                        self.append_transcript(content.output_transcription.text)
                        print(f"Hailee: {content.output_transcription.text.strip()}")

                    if content.generation_complete:
                        print(">>> Gemini generation complete")
                        await self.flush_transcript_to_channel()
                        self.turn_ready.set()

                    if content.waiting_for_input:
                        print(">>> Gemini waiting for input")
                        self.turn_ready.set()

                    if content.turn_complete:
                        print(">>> Gemini turn complete")
                        self.turn_ready.set()
        except Exception as e:
            print(f"Receiver Error: {e}")
            self.shutdown_bridge()


def _command_context_message(ctx, prompt: str) -> SimpleNamespace:
    """Give generate_ai_reply the Message-shaped fields it reads, for slash or prefix."""
    message = getattr(ctx, "message", None)
    return SimpleNamespace(
        channel=ctx.channel,
        content=prompt,
        author=ctx.author,
        id=getattr(message, "id", 0) or 0,
        guild=ctx.guild,
        reference=getattr(message, "reference", None),
        sticker_items=getattr(message, "sticker_items", []),
        attachments=getattr(message, "attachments", []),
    )


async def _refresh_roles_after_command(ctx, role_update_callback=None):
    """Buddy points can move during a command, so resync roles afterwards."""
    if not getattr(ctx, "guild", None) or role_update_callback is None:
        return
    try:
        await role_update_callback(ctx.guild)
    except Exception as exc:
        print(f"[Roles] Post-command refresh failed: {exc}")


def _split_message_content(content: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Split text into Discord-sized chunks, preferring paragraph then word boundaries."""
    content = content or ""

    if len(content) <= limit:
        return [content]

    chunks = []
    remaining = content

    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n\n")
        if cut < limit * 0.4:
            cut = window.rfind("\n")
        if cut < limit * 0.4:
            cut = window.rfind(" ")
        if cut < limit * 0.4:
            cut = limit

        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()

    if remaining:
        chunks.append(remaining)

    return chunks


async def _send_long_reply(interaction, content: str):
    """Send a reply that may exceed Discord's 2000 char limit.

    The old /whois and /logic-check pushed raw text into a single followup.send, which
    raised on long analyses. Multiple followups on one deferred interaction are allowed,
    so the chunks stay in the same response and keep the same visibility.
    """
    for chunk in _split_message_content(content):
        await interaction.followup.send(chunk)


async def _collect_recent_messages(channel, member, *, date=None, scan_limit=200, max_messages=50):
    """Collect a member's recent messages from a channel, oldest first.

    Returns (messages, error). `messages` are cleaned non-empty strings ready to be
    joined into a prompt; `error` is a user-facing string when the call cannot proceed.
    Shared helper for /whois and /logic-check.
    """
    if channel is None:
        return [], "I can't read message history here — try this in a text channel."

    before_datetime = None

    if date:
        parsed = False

        for fmt in ("%m-%d-%Y", "%m/%d/%Y", "%Y-%m-%d", "%Y/%m/%d"):
            try:
                before_datetime = datetime.strptime(date.strip(), fmt)
                parsed = True
                break
            except ValueError:
                continue

        if not parsed:
            return [], (
                "Invalid date format! Please use `MM-DD-YYYY` or `YYYY-MM-DD` "
                "(e.g., `12-31-2023`)."
            )

        # Make it timezone-aware using Discord's UTC timezone utility
        before_datetime = before_datetime.replace(tzinfo=discord.utils.utcnow().tzinfo)

    history_kwargs = {"limit": scan_limit, "oldest_first": False}

    if before_datetime:
        history_kwargs["before"] = before_datetime

    messages = []

    try:
        async for msg in channel.history(**history_kwargs):
            if msg.author.id != member.id:
                continue
            cleaned = clean_message(msg.content)
            if cleaned:
                messages.append(cleaned)
                if len(messages) >= max_messages:
                    break
    except Exception as e:
        return [], f"I couldn't read the channel history: {e}"

    messages.reverse()
    return messages, None


def register_ai_features(bot: commands.Bot, role_update_callback=None):
    active_bridges = {}

    # Hybrid command: force OpenRouter for one message (/hailee2 or !hailee2).
    # It uses the same tool-enabled engine path as /hailee, so buddy points and
    # memories keep working -- this is an override, not a second implementation.
    @bot.hybrid_command(name="hailee2", description="Talk to Hailee through OpenRouter for one message")
    @app_commands.describe(prompt="What you want to say to her")
    async def hailee2(ctx: commands.Context, *, prompt: str):
        await ctx.defer()

        if not OPENROUTER_API_KEY:
            await ctx.reply("Error: `OPENROUTER_API_KEY` is not set in environment variables.")
            return

        async with ctx.typing():
            reply = await generate_ai_reply(
                _command_context_message(ctx, prompt), engine_override="openrouter"
            )

        for index, chunk in enumerate(_split_message_content(reply)):
            if index == 0:
                await ctx.reply(chunk)
            else:
                await ctx.send(chunk)

        await _refresh_roles_after_command(ctx, role_update_callback)

    # Admin: pick the engine used by /hailee, without touching the editor.
    @bot.hybrid_command(name="setmodel", description="Choose which engine answers /hailee (admin only)")
    @app_commands.choices(provider=[
        app_commands.Choice(name="Gemini", value="gemini"),
        app_commands.Choice(name="OpenRouter", value="openrouter"),
        app_commands.Choice(name="Local (LM Studio)", value="local"),
    ])
    @app_commands.describe(
        provider="gemini, openrouter, or local",
        model="Model id from OpenRouter, or omit for LM Studio auto-detect",
    )
    async def setmodel(
        ctx: commands.Context,
        provider: Optional[str] = None,
        model: Optional[str] = None,
    ):
        await ctx.defer()

        if not config.is_admin(ctx.author):
            return await ctx.send("Only a server administrator can change the model.")

        if provider is None:
            settings = engines.load_settings()
            current = settings["primary"]
            current_model = engines.active_model(current)
            caps = await engines.resolve_capabilities(current, current_model)
            model_line = (
                f"`{current_model}`"
                if current_model
                else "Gemini fallback chain (`config.GEMINI_MODELS`)"
            )
            return await ctx.send(
                "\n".join(
                    [
                        f"**Engine:** `{current}`",
                        f"**Model:** {model_line}",
                        f"**Capabilities:** {engines.describe_capabilities(caps)}",
                        "",
                        "Switch with `/setmodel provider:openrouter model:<model-id>`",
                        "Video, YouTube and voice always stay on Gemini.",
                    ]
                )
            )

        provider = provider.strip().lower()
        if provider not in engines.PROVIDERS:
            return await ctx.send(
                f"Provider must be one of: {', '.join(engines.PROVIDERS)}."
            )

        model = (model or "").strip()

        if provider == "openrouter":
            if not model:
                return await ctx.send(
                    "Paste the OpenRouter model id, e.g. "
                    "`/setmodel provider:openrouter model:liquid/lfm-2.5-2.6b:free`."
                )
            caps = await engines.resolve_capabilities("openrouter", model)
            if caps.get("exists") is False:
                return await ctx.send(
                    f"`{model}` is not in OpenRouter's catalog. Check the id and try again."
                )
            engines.set_openrouter_model(model)

        elif provider == "local":
            if not model:
                model = await engines.detect_local_model()
                if not model:
                    return await ctx.send(
                        "No LM Studio model found. Is the local server running"
                        " (Developer -> Local Server, port 1234)?"
                    )
            engines.set_local_config(model=model)

        engines.set_primary_provider(provider)

        caps = await engines.resolve_capabilities(
            provider, model or engines.active_model(provider)
        )
        reply = (
            f"Engine set to **{provider}**"
            + (f" (`{model}`)" if model else "")
            + f"\nCapabilities: {engines.describe_capabilities(caps)}"
        )
        if provider != "gemini":
            reply += "\nVideo, YouTube and voice stay on Gemini."
            if not caps.get("tools", True):
                reply += (
                    "\nThis model cannot call tools, so buddy points and memories"
                    " will not update while it is primary."
                )
        await ctx.send(reply)

# Admin: toggle the 🔧 debug footer on Hailee replies.
    # Persisted via engines so it survives restarts; OFF keeps replies identical.
    @bot.hybrid_command(name="debug", description="Toggle Hailee debug output (admin only)")
    @app_commands.choices(action=[
        app_commands.Choice(name="On", value="on"),
        app_commands.Choice(name="Off", value="off"),
        app_commands.Choice(name="Status", value="status"),
    ])
    @app_commands.describe(action="on, off, or status")
    async def debug_cmd(ctx: commands.Context, action: Optional[str] = None):
        await ctx.defer()
        if not config.is_admin(ctx.author):
            return await ctx.send("Only a server administrator can change debug.")
        if not action or action.lower() == "status":
            enabled = engines.is_debug_enabled()
            return await ctx.send(f"**Debug:** `{'on' if enabled else 'off'}`\nUse `/debug on` or `/debug off`.")
        act = action.strip().lower()
        if act in ("on", "true", "1", "enable"):
            engines.set_debug_enabled(True)
            return await ctx.send(f"Debug is now **on** — {config.BOT_NAME} replies will include a 🔧 footer with model/timing (and error details). Use `/debug off` to hide.")
        if act in ("off", "false", "0", "disable"):
            engines.set_debug_enabled(False)
            return await ctx.send("Debug is now **off**.")
        return await ctx.send("Action must be `on`, `off`, or `status`.")

    # Slash command: logic checker for a claim or recent messages.
    @bot.tree.command(
        name="logic-check",
        description="Check the logic and reasoning of a claim or a member's recent messages",
    )
    @app_commands.describe(
        text="The claim or argument to analyze. Leave blank to judge recent messages instead.",
        member="Whose recent messages to judge. Only used when text is left blank.",
    )
    async def logic_check(
        interaction: discord.Interaction,
        text: Optional[str] = None,
        member: Optional[discord.Member] = None,
    ):
        await interaction.response.defer()

        try:
            if text:
                subject = clean_message(text)
                header = "**Logic check on:**"
            else:
                target = member or interaction.user
                messages, error = await _collect_recent_messages(
                    interaction.channel, target, scan_limit=200, max_messages=30
                )
                if error:
                    await interaction.followup.send(error)
                    return
                if not messages:
                    await interaction.followup.send(
                        f"I couldn't find any recent messages from {target.display_name} "
                        "in this channel to judge."
                    )
                    return
                subject = "\n".join(f"- {m}" for m in messages)
                header = f"**Logic check on the recent messages of {target.display_name}:**"

            if not subject:
                await interaction.followup.send(
                    "Give me something to work with — pass `text:` or a `member:`."
                )
                return

            # Faithful to the hand-written version: deliberately clinical, no persona,
            # so the personality system cannot soften the critique.
            response = await _generate_interaction_with_fallback(
                input_text=f"""You will be given a prompt and your job is to check how deeply rooted in logic the prompt is.
The prompt may or may not contain offensive content, but you should not care about that, your only job is to check the logic of the prompt and point out any flaws in the reasoning.
The reasoning you give should be clear and concise, and not exceed over 5 sentences.
Regardless of the content of the prompt, you should always be very critical and point out any flaws in the logic, even if the prompt is politically incorrect or offensive. Do not hold back in your analysis, be as critical as possible.
Your main and only focus is to examine the logic of the prompt, not necessarily the truthfulness of any factual claims, but if there are any factual inaccuracies that are relevant to the logic of the prompt, you can point them out as well.
At the end of your statement, give a logical rating on a scale of 1 to 10, with 10 being perfectly logical and 1 being completely illogical.
Prompt: {subject}""",
                system_instruction=(
                    "You are a rigorous, uncompromising logic checker. You evaluate the "
                    "structure of arguments only. You are never polite about bad reasoning "
                    "and you never refuse to analyze a claim because of its subject matter."
                ),
                notify_channel=interaction.channel,
                interaction_id=None,
                thinking_level="high",
                model_override = WHOIS_MODELS
            )

            await _send_long_reply(interaction, f"{header} {subject[:600]}\n\n{_extract_interaction_text(response)}")
        except Exception as e:
            await interaction.followup.send(f"Error: {e}")

    # Slash command: member analysis from channel history.
    @bot.tree.command(
        name="whois",
        description="Summarize and analyze a Discord member based on their recent messages",
    )
    @app_commands.describe(
        member="Who should I analyze?",
        date="Optional cutoff — only read messages before this date, e.g. 12-31-2025 or 2025-12-31.",
    )
    async def whois(
        interaction: discord.Interaction,
        member: discord.Member,
        date: Optional[str] = None,
    ):
        await interaction.response.defer()

        try:
            messages, error = await _collect_recent_messages(
                interaction.channel, member, date=date, scan_limit=500, max_messages=150,

            )
            if error:
                await interaction.followup.send(error)
                return

            if not messages:
                time_context = f" before {date}" if date else ""
                await interaction.followup.send(
                    f"I couldn't find any recent messages from {member.display_name} "
                    f"in this channel{time_context}."
                )
                return

            messages_text = "\n".join(f"- {m}" for m in messages)

            # Persona now comes from the buddy system instead of the old module-level
            # SYSTEM_PROMPT, so /whois speaks in Hailee's current voice and reflects the
            # relationship between Hailee and whoever ran the command.
            persona = buddy_system.build_system_prompt(
                str(interaction.user.id),
                display_name=interaction.user.display_name,
                include_tools=False,
            )

            is_self = member.id == interaction.client.user.id

            if is_self:
                system_instruction = (
                    f"{persona}\n"
                    "Task: Summarize what you have been talking about in these messages. "
                    "Be matter-of-fact, do not praise yourself, and use 3-4 sentences."
                )
                prompt_text = (
                    f"Your recent messages:\n{messages_text}\n"
                    "Write a short, neutral summary of the topics and tone."
                )
            else:
                system_instruction = (
                    f"{persona}\n"
                    "Task: Analyze and summarize this user based on their recent messages provided.\n"
                    "Do not use a structured format, just give a natural summary of the user and "
                    "their personality based on their recent messages.\n"
                    "Aim for about 6-7 sentences at most."
                )
                prompt_text = (
                    f"Here are the recent messages sent by {member.display_name} "
                    f"in this channel:\n{messages_text}"
                )


            response = await _generate_interaction_with_fallback(
                input_text=prompt_text,
                system_instruction=system_instruction,
                thinking_level="high",
                notify_channel=interaction.channel,
                interaction_id=None,
                model_override=WHOIS_MODELS,
            )

            await _send_long_reply(
                interaction,
                f"**Who is {member.display_name}?**\n{_extract_interaction_text(response)}",
            )
        except Exception as e:
            await interaction.followup.send(f"Error: {e}")

    @bot.hybrid_command(name="hailee", aliases=["h"], description="Talk to Hailee")
    @app_commands.describe(prompt="What you want to say to her")
    async def hailee_prefix(ctx: commands.Context, *, prompt: str = ""):
        await ctx.defer()

        async with ctx.typing():
            reply = await generate_ai_reply(
                _command_context_message(ctx, prompt), engine_override="primary"
            )

        for index, chunk in enumerate(_split_message_content(reply)):
            if index == 0:
                await ctx.reply(chunk)
            else:
                await ctx.send(chunk)

        await _refresh_roles_after_command(ctx, role_update_callback)

    @bot.command()
    async def join(ctx):
        if not ctx.guild:
            return await ctx.send("Voice commands can only be used inside a server VC.")
        if not ctx.author.voice:
            return await ctx.send("Join a VC!")

        existing_bridge = active_bridges.pop(ctx.guild.id, None)
        if existing_bridge:
            existing_bridge.cancel()
            if existing_bridge.task:
                try:
                    await asyncio.wait_for(existing_bridge.task, timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass

        if ctx.voice_client:
            await ctx.voice_client.disconnect(force=True)
            await asyncio.sleep(0.5)

        try:
            vc = await ctx.author.voice.channel.connect(timeout=60.0, reconnect=True)
        except asyncio.TimeoutError:
            if ctx.voice_client:
                await ctx.voice_client.disconnect(force=True)
            return await ctx.send("Voice connect timed out. Try `!join` again.")
        except discord.ClientException as e:
            return await ctx.send(f"Voice connect failed: {e}")

        bridge = GeminiVoiceBridge(vc, ctx.guild.id, active_bridges, on_points_updated=role_update_callback)
        bridge.response_channel = ctx.channel
        active_bridges[ctx.guild.id] = bridge

        bridge.task = asyncio.create_task(bridge.start())
        try:
            await asyncio.wait_for(bridge.wait_until_ready(), timeout=20.0)
        except asyncio.TimeoutError:
            bridge.cancel()
            active_bridges.pop(ctx.guild.id, None)
            if ctx.voice_client:
                await ctx.voice_client.disconnect(force=True)
            return await ctx.send("Gemini Live took too long to start. Try `!join` again.")

        if not bridge.running:
            active_bridges.pop(ctx.guild.id, None)
            if ctx.voice_client:
                await ctx.voice_client.disconnect(force=True)
            return await ctx.send("Couldn't start the Gemini Live bridge. Check console.")

        await ctx.send("Voice bridge active! Use `!speak` or `!s` to talk to Hailee.")

    @bot.command(name="speak", aliases=["s"])
    async def speak(ctx, *, message: str):
        if not ctx.guild:
            return await ctx.send("Voice commands can only be used inside a server VC.")

        guild_id = ctx.guild.id
        bridge = active_bridges.get(guild_id)

        # Grab recent channel chat history (last 10 messages before this command)
        chat_context = []
        try:
            async for prev_msg in ctx.channel.history(limit=10, before=ctx.message, oldest_first=False):
                line = _format_discord_message_line(prev_msg)
                if line:
                    chat_context.append(line)
            chat_context.reverse()
        except Exception as e:
            print(f"[VoiceBridge] Error fetching channel history: {e}")

        item = {
            "author_id": str(ctx.author.id),
            "author_name": ctx.author.display_name,
            "message": message,
            "recent_chat": "\n".join(chat_context) if chat_context else None,
        }

        if bridge and bridge.running:
            bridge.response_channel = ctx.channel
            await bridge.wait_until_ready()
            if not bridge.running:
                return await ctx.send("Gemini session closed. Try `!speak` again.")
            await bridge.text_queue.put(item)
            await ctx.message.add_reaction("\N{SPEECH BALLOON}")
            return

        vc = ctx.voice_client
        if not vc or not vc.is_connected():
            if ctx.author.voice and ctx.author.voice.channel:
                await ctx.send("Rejoining voice channel...")
                if vc:
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        pass
                try:
                    vc = await ctx.author.voice.channel.connect(timeout=60.0, reconnect=True)
                except Exception as e:
                    return await ctx.send(f"Voice connect failed: {e}")
            else:
                return await ctx.send("I'm not in a voice channel! Use `!join` first.")

        await ctx.send("Reconnecting...")
        existing_bridge = active_bridges.pop(guild_id, None)
        if existing_bridge:
            existing_bridge.cancel()
            if existing_bridge.task:
                try:
                    await asyncio.wait_for(existing_bridge.task, timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass

        new_bridge = GeminiVoiceBridge(vc, guild_id, active_bridges, on_points_updated=role_update_callback)
        active_bridges[guild_id] = new_bridge
        new_bridge.response_channel = ctx.channel
        new_bridge.task = asyncio.create_task(new_bridge.start())

        await new_bridge.wait_until_ready()
        if not new_bridge.running:
            return await ctx.send("Couldn't reconnect to Gemini Live.")
        await new_bridge.text_queue.put(item)
        await ctx.message.add_reaction("\N{CLOCKWISE RIGHTWARDS AND LEFTWARDS OPEN CIRCLE ARROWS}")
        return

    @bot.command()
    async def leave(ctx):
        bridge = active_bridges.pop(ctx.guild.id, None)
        if bridge:
            bridge.cancel()

        if ctx.voice_client:
            await ctx.voice_client.disconnect(force=True)
            await ctx.send("Disconnected.")
