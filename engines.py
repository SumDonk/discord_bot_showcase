"""Model engine registry and the OpenAI-compatible chat transport.

Three engines are exposed to the bot:

    gemini      handled by ai_stuff's Interactions API path (not in this module)
    openrouter  OpenAI-compatible, needs OPENROUTER_API_KEY
    local       OpenAI-compatible, e.g. LM Studio on http://localhost:1234

This module owns the parts both non-Gemini engines share: persisted settings,
capability discovery, the tool-calling loop, and payload translation. It never
imports ai_stuff -- tools and schemas are passed in by the caller, so there is no
circular import and this file stays unit-testable on its own.

Settings live in model_settings.json so /setmodel survives a restart.
Environment variables still win as *defaults* on first run.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import Any, Dict, List, Optional

import aiohttp

import config

SETTINGS_FILE = "model_settings.json"

DEFAULT_OPENROUTER_MODEL = config.OPENROUTER_MODEL
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
DEFAULT_LOCAL_ENDPOINT = config.LOCAL_MODEL_ENDPOINT

PROVIDERS = ("gemini", "openrouter", "local")

CHAT_TIMEOUT_SECONDS = 120
CATALOG_TIMEOUT_SECONDS = 8
CATALOG_TTL_SECONDS = 600
MAX_TOOL_TURNS = 3

# Capability of engines we do not need to ask anyone about.
_GEMINI_CAPS = {
    "exists": True,
    "images": True,
    "video": True,
    "tools": True,
    "note": "native multimodal",
}
_LOCAL_CAPS = {
    "exists": None,
    "images": False,
    "video": False,
    "tools": True,
    "note": "LM Studio: text only unless the model says otherwise",
}

_catalog_cache: Dict[str, Any] = {"fetched_at": 0.0, "models": {}}
_settings_cache: Optional[Dict[str, Any]] = None


class EngineError(RuntimeError):
    """Raised when an OpenAI-compatible engine cannot answer.

    `status` is the HTTP status when there was one, else None. Callers use it to
    decide whether to fall back quietly (429/5xx/timeout) or surface the problem.
    """

    def __init__(self, provider: str, message: str, status: Optional[int] = None):
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.status = status
        self.detail = message


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _env(name: str, default: str = "") -> str:
    return os.getenv(name) or default


def default_settings() -> Dict[str, Any]:
    return {
        "primary": _env("PRIMARY_ENGINE", config.PRIMARY_ENGINE),
        "openrouter": {"model": _env("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL)},
        "local": {
            "endpoint": _env("LOCAL_MODEL_ENDPOINT", DEFAULT_LOCAL_ENDPOINT),
            "model": _env("LOCAL_MODEL_NAME", config.LOCAL_MODEL_NAME),
        },
        "debug": {"enabled": _env("DEBUG_BOT", "").lower() in ("1", "true", "yes")},
        "updated": None,
    }


def _merge_settings(base: Dict[str, Any], stored: Dict[str, Any]) -> Dict[str, Any]:
    for key, value in stored.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key].update({k: v for k, v in value.items() if v is not None})
        elif value is not None:
            base[key] = value
    return base


def load_settings(force: bool = False) -> Dict[str, Any]:
    global _settings_cache
    if _settings_cache is not None and not force:
        return _settings_cache

    settings = default_settings()
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as handle:
                stored = json.load(handle)
            if isinstance(stored, dict):
                settings = _merge_settings(settings, stored)
        except Exception as exc:  # corrupt file should not stop the bot
            print(f"[Engine] Could not read {SETTINGS_FILE}: {exc}")

    if settings.get("primary") not in PROVIDERS:
        print(f"[Engine] Unknown primary '{settings.get('primary')}', using gemini.")
        settings["primary"] = "gemini"

    _settings_cache = settings
    return settings


def save_settings(settings: Dict[str, Any]) -> Dict[str, Any]:
    global _settings_cache
    settings["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as handle:
            json.dump(settings, handle, indent=2)
    except Exception as exc:
        print(f"[Engine] Could not write {SETTINGS_FILE}: {exc}")
    _settings_cache = settings
    return settings


def get_primary_provider() -> str:
    return str(load_settings().get("primary") or "gemini")


def set_primary_provider(provider: str) -> Dict[str, Any]:
    if provider not in PROVIDERS:
        raise ValueError(f"provider must be one of {', '.join(PROVIDERS)}")
    settings = load_settings()
    settings["primary"] = provider
    return save_settings(settings)


def set_openrouter_model(model: str) -> Dict[str, Any]:
    settings = load_settings()
    settings.setdefault("openrouter", {})["model"] = model.strip()
    return save_settings(settings)


def is_debug_enabled() -> bool:
    settings = load_settings()
    debug = settings.get("debug") or {}
    return bool(debug.get("enabled"))


def set_debug_enabled(enabled: bool) -> Dict[str, Any]:
    settings = load_settings()
    settings.setdefault("debug", {})["enabled"] = bool(enabled)
    return save_settings(settings)


def set_local_config(model: Optional[str] = None, endpoint: Optional[str] = None) -> Dict[str, Any]:
    settings = load_settings()
    local = settings.setdefault("local", {})
    if model is not None:
        local["model"] = model.strip()
    if endpoint:
        local["endpoint"] = endpoint.strip()
    return save_settings(settings)


def active_model(provider: str) -> str:
    settings = load_settings()
    if provider == "openrouter":
        return str(settings.get("openrouter", {}).get("model") or DEFAULT_OPENROUTER_MODEL)
    if provider == "local":
        return str(settings.get("local", {}).get("model") or "")
    # Gemini uses the rotating chain in config.GEMINI_MODELS, not one pinned id.
    return ""


# ---------------------------------------------------------------------------
# Capabilities
# ---------------------------------------------------------------------------


async def _fetch_openrouter_catalog(force: bool = False) -> Dict[str, Dict[str, Any]]:
    fresh_enough = time.time() - float(_catalog_cache.get("fetched_at") or 0) < CATALOG_TTL_SECONDS
    if _catalog_cache["models"] and fresh_enough and not force:
        return _catalog_cache["models"]

    try:
        timeout = aiohttp.ClientTimeout(total=CATALOG_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(OPENROUTER_MODELS_URL) as resp:
                if resp.status != 200:
                    print(f"[Engine] Model catalog returned HTTP {resp.status}")
                    return _catalog_cache["models"]
                payload = await resp.json()
    except Exception as exc:
        print(f"[Engine] Model catalog unavailable: {exc}")
        return _catalog_cache["models"]

    models: Dict[str, Dict[str, Any]] = {}
    for entry in payload.get("data", []) or []:
        model_id = entry.get("id")
        if not model_id:
            continue
        architecture = entry.get("architecture") or {}
        modalities = architecture.get("input_modalities") or ["text"]
        parameters = entry.get("supported_parameters") or []
        models[model_id] = {
            "name": entry.get("name") or model_id,
            "images": "image" in modalities,
            "video": "video" in modalities,
            "tools": "tools" in parameters,
            "reasoning": "reasoning" in parameters,
            "context": entry.get("context_length"),
        }

    _catalog_cache["models"] = models
    _catalog_cache["fetched_at"] = time.time()
    return models


async def resolve_capabilities(provider: str, model: str = "") -> Dict[str, Any]:
    """Best-effort capability description for a provider/model pair."""
    if provider == "gemini":
        return dict(_GEMINI_CAPS)

    if provider == "local":
        caps = dict(_LOCAL_CAPS)
        caps["model"] = model or "(auto-detect)"
        return caps

    if provider == "openrouter":
        catalog = await _fetch_openrouter_catalog()
        model = model or active_model("openrouter")
        info = catalog.get(model)
        if info:
            return {
                "exists": True,
                "images": bool(info.get("images")),
                "video": bool(info.get("video")),
                "tools": bool(info.get("tools")),
                "reasoning": bool(info.get("reasoning")),
                "context": info.get("context"),
                "name": info.get("name"),
                "note": "",
            }
        return {
            "exists": None if not catalog else False,
            "images": False,
            "video": False,
            "tools": True,
            "note": "not in catalog" if catalog else "catalog unavailable",
        }

    raise ValueError(f"Unknown provider '{provider}'")


def describe_capabilities(caps: Dict[str, Any]) -> str:
    parts = ["text"]
    if caps.get("images"):
        parts.append("image")
    if caps.get("video"):
        parts.append("video")
    bits = ["+".join(parts)]
    bits.append("tools" if caps.get("tools") else "no tools")
    if caps.get("context"):
        bits.append(f"{int(caps['context']) // 1000}k ctx")
    note = caps.get("note")
    if note:
        bits.append(str(note))
    return " | ".join(bits)


def pick_engine_for_input(kind: str) -> str:
    """Route by content type. Media stays on Gemini; text follows the primary."""
    if kind in ("video", "youtube", "voice"):
        return "gemini"
    return get_primary_provider()


# ---------------------------------------------------------------------------
# Local model discovery
# ---------------------------------------------------------------------------


def _models_url(endpoint: str) -> str:
    if endpoint.rstrip("/").endswith("/chat/completions"):
        return endpoint.rstrip("/")[: -len("/chat/completions")] + "/models"
    return endpoint.rstrip("/") + "/models"


async def list_local_models(endpoint: Optional[str] = None) -> List[str]:
    endpoint = endpoint or str(load_settings().get("local", {}).get("endpoint") or DEFAULT_LOCAL_ENDPOINT)
    timeout = aiohttp.ClientTimeout(total=3)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(_models_url(endpoint)) as resp:
                if resp.status != 200:
                    return []
                payload = await resp.json()
    except Exception:
        return []
    return [str(m.get("id")) for m in payload.get("data", []) or [] if m.get("id")]


async def detect_local_model(endpoint: Optional[str] = None) -> str:
    models = await list_local_models(endpoint)
    for model_id in models:
        if "embed" not in model_id.lower():
            return model_id
    return models[0] if models else ""


# ---------------------------------------------------------------------------
# OpenAI-compatible transport
# ---------------------------------------------------------------------------


def to_openai_tools(flat_schema: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Convert ai_stuff's flat {type,name,parameters} list to OpenAI's nested shape."""
    converted = []
    for tool in flat_schema or []:
        body = {k: v for k, v in tool.items() if k != "type"}
        converted.append({"type": "function", "function": body})
    return converted


def _parse_arguments(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        return {}


async def _run_tool(tool_map: Dict[str, Any], name: str, args: Dict[str, Any]) -> str:
    if name not in tool_map:
        return f"ERROR: unknown tool '{name}'."
    try:
        result = tool_map[name](**args)
        if asyncio.iscoroutine(result):
            result = await result
        return str(result)
    except Exception as exc:
        return f"Error: {exc}"


def _endpoint_and_headers(provider: str) -> tuple:
    if provider == "openrouter":
        api_key = os.getenv("OPENROUTER_API_KEY")
        if not api_key:
            raise EngineError(provider, "OPENROUTER_API_KEY is not set")
        return OPENROUTER_CHAT_URL, {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
    if provider == "local":
        endpoint = str(
            load_settings().get("local", {}).get("endpoint") or DEFAULT_LOCAL_ENDPOINT
        )
        return endpoint, {"Content-Type": "application/json"}
    raise EngineError(provider, "not an OpenAI-compatible provider")


async def _post_chat(
    provider: str,
    endpoint: str,
    headers: Dict[str, str],
    payload: Dict[str, Any],
    timeout: int,
) -> Dict[str, Any]:
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.post(endpoint, headers=headers, json=payload) as resp:
                body = await resp.text()
                if resp.status != 200:
                    raise EngineError(
                        provider,
                        f"HTTP {resp.status}: {body[:300]}",
                        status=resp.status,
                    )
                try:
                    return json.loads(body)
                except ValueError as exc:
                    raise EngineError(
                        provider, f"invalid JSON response: {exc}"
                    ) from exc
    except asyncio.TimeoutError as exc:
        raise EngineError(provider, f"timed out after {timeout}s") from exc
    except aiohttp.ClientError as exc:
        raise EngineError(provider, f"connection error: {exc}") from exc


async def chat_with_tools(
    provider: str,
    messages: List[Dict[str, Any]],
    model: Optional[str] = None,
    tools_schema: Optional[List[Dict[str, Any]]] = None,
    tool_map: Optional[Dict[str, Any]] = None,
    temperature: float = 0.85,
    max_turns: int = MAX_TOOL_TURNS,
    timeout: int = CHAT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Run one OpenAI-compatible conversation, executing tool calls as they come.

    Returns {"text", "tool_calls", "model", "turns"}. Raises EngineError on any
    transport or protocol failure so the caller can fall back to Gemini.
    """
    if provider not in ("openrouter", "local"):
        raise EngineError(provider, "not an OpenAI-compatible provider")

    endpoint, headers = _endpoint_and_headers(provider)
    model = model or active_model(provider)

    if provider == "local" and not model:
        model = await detect_local_model(endpoint) or "default"

    conversation = list(messages)
    tool_calls_made = 0
    tools = to_openai_tools(tools_schema) if tools_schema else []

    for turn in range(max_turns + 1):
        payload: Dict[str, Any] = {
            "model": model,
            "messages": conversation,
            "temperature": temperature,
        }
        if tools and tool_map:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if provider == "openrouter":
            caps = await resolve_capabilities("openrouter", model)
            if caps.get("reasoning"):
                payload["reasoning"] = {"enabled": True}

        data = await _post_chat(provider, endpoint, headers, payload, timeout)
        choices = data.get("choices") or []
        if not choices:
            raise EngineError(provider, "response contained no choices")

        message = choices[0].get("message") or {}
        content = (message.get("content") or "").strip()
        calls = message.get("tool_calls") or []

        if calls and tool_map and turn < max_turns:
            tool_calls_made += len(calls)
            conversation.append(
                {
                    "role": "assistant",
                    "content": message.get("content") or "",
                    "tool_calls": calls,
                }
            )
            for call in calls:
                function = call.get("function") or {}
                name = str(function.get("name") or "")
                arguments = _parse_arguments(function.get("arguments"))
                result = await _run_tool(tool_map, name, arguments)
                print(f"[Engine] {provider} tool '{name}' -> {result[:120]}")
                conversation.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(call.get("id") or ""),
                        "name": name,
                        "content": result,
                    }
                )
            continue

        if content:
            return {
                "text": clean_reply(content),
                "tool_calls": tool_calls_made,
                "model": model,
                "turns": turn + 1,
            }

        if calls:
            # Model still wants tools but we are out of turns; do not loop forever.
            raise EngineError(provider, f"tool loop exceeded {max_turns} turns")

        raise EngineError(provider, "response contained no text")

    raise EngineError(provider, "no reply produced")


_SPEAKER_PREFIX = re.compile(
    rf"^\s*(?:\[?{re.escape(config.BOT_NAME)}\]?|\*?{re.escape(config.BOT_NAME)}\*?)"
    r"\s*(?:says|replies|said)?\s*:\s*",
    re.I,
)
_ACTION_PREFIX = re.compile(r"^\*[^*]{1,80}\*\s*")


def clean_reply(text: str) -> str:
    """Strip small-model artifacts (speaker tags, leading *action*, wrapper quotes)."""
    cleaned = (text or "").strip()
    cleaned = _SPEAKER_PREFIX.sub("", cleaned)
    cleaned = _ACTION_PREFIX.sub("", cleaned)
    if len(cleaned) > 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = cleaned[1:-1].strip()
    return cleaned