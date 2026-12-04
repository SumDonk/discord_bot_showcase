"""Shared local-model engine: LM Studio transport, output cleaning, model auto-detection.

Used by both entrypoints in this folder:
  * main.py -> a standalone, fully offline bot
  * plugin.py -> optional commands inside the main bot

One engine is shared on purpose so the two entrypoints cannot drift apart.
"""
import asyncio
import os
import re
from typing import Optional

import aiohttp
from dotenv import load_dotenv

load_dotenv()

try:  # imported as a package by the main bot
    from local_model import local_personalities
except ImportError:  # run directly, e.g. python local_model/main.py
    import local_personalities

DEFAULT_ENDPOINT = "http://localhost:1234/v1/chat/completions"
BOT_NAME = os.getenv("BOT_NAME", "Hailee")

LOCAL_MODEL_ENDPOINT = os.getenv("LOCAL_MODEL_ENDPOINT", DEFAULT_ENDPOINT)
# Intentionally blank by default: get_active_local_model() asks LM Studio what is
# actually loaded, so swapping models needs no code or .env edit. Set it only if you
# want to pin one, e.g. LOCAL_MODEL_NAME=your-model-id
LOCAL_MODEL_NAME = os.getenv("LOCAL_MODEL_NAME", "")

REQUEST_TIMEOUT_SECONDS = 60

# Stop sequences from both prior versions, so a model that drifts into script format
# still gets cut off cleanly.
STOP_TOKENS = ["\nUser:", "\n[Recent", "\n[Speaker", "\nTester:", "<end_of_turn>"]


def clean_message_text(text: str) -> str:
    """Strip Discord mentions and channel references from an incoming message."""
    if not text:
        return ""
    text = text.replace("@everyone", "").replace("@here", "")
    text = re.sub(r"<@!?\d+>", "", text)
    text = re.sub(r"<@&\d+>", "", text)
    text = re.sub(r"<#\d+>", "", text)
    return text.strip()


def clean_local_model_output(text: str) -> str:
    """Strip speaker tags, leading roleplay actions, and wrapper quotes from a reply.

    Small uncensored models like to open with "*sighs* Name says:" - three of
    those habits get removed here so the text posted to Discord reads like a person.
    """
    if not text:
        return ""

    cleaned = re.sub(
        rf"^(?:\[?{re.escape(BOT_NAME)}\]?|\*?{re.escape(BOT_NAME)}\*?)"
        r"(?:\s*(?:says|replies|said))?:\s*",
        "",
        text.strip(),
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"^\*[^*]+\*\s*", "", cleaned)

    if cleaned.startswith('"') and cleaned.endswith('"') and len(cleaned) > 2:
        cleaned = cleaned[1:-1].strip()

    return cleaned.strip()


async def get_active_local_model(session: aiohttp.ClientSession) -> str:
    """Return the pinned model name, or ask LM Studio what is currently loaded."""
    if LOCAL_MODEL_NAME:
        return LOCAL_MODEL_NAME

    try:
        models_endpoint = LOCAL_MODEL_ENDPOINT.replace("/chat/completions", "/models")
        async with session.get(models_endpoint, timeout=aiohttp.ClientTimeout(total=3)) as resp:
            if resp.status == 200:
                data = await resp.json()
                models = data.get("data", [])
                for m in models:
                    model_id = m.get("id", "")
                    if "embed" not in model_id.lower():
                        return model_id
                if models:
                    return models[0].get("id", "default")
    except Exception:
        pass

    return "default"


async def generate_local_reply(
    user_message: str,
    author_name: str = "User",
    context_lines: Optional[list] = None,
    system_prompt: Optional[str] = None,
    temperature: float = 0.8,
) -> str:
    """Send a prompt to the local LM Studio server and return its reply.

    system_prompt lets the in-bot plugin inject the real buddy-aware
    persona while the standalone bot keeps local_personalities.BASE_PROMPT. The
    transport stays shared either way.
    """
    cleaned_input = clean_message_text(user_message)

    messages = [{"role": "system", "content": system_prompt or local_personalities.BASE_PROMPT}]

    if context_lines:
        context_block = "\n".join(context_lines[-8:])
        messages.append({
            "role": "user",
            "content": f"[Recent channel chat context]:\n{context_block}\n\n{author_name}: {cleaned_input}",
        })
    else:
        messages.append({"role": "user", "content": f"{author_name}: {cleaned_input}"})

    try:
        async with aiohttp.ClientSession() as session:
            payload = {
                "model": await get_active_local_model(session),
                "messages": messages,
                "temperature": temperature,
                "stop": STOP_TOKENS,
            }

            async with session.post(
                LOCAL_MODEL_ENDPOINT,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
            ) as resp:
                if resp.status != 200:
                    err = await resp.text()
                    return f"LM Studio error ({resp.status}): {err[:150]}"

                data = await resp.json()
                choices = data.get("choices", [])
                if not choices:
                    return "Local model returned an empty response."

                raw = choices[0].get("message", {}).get("content", "").strip()
                return clean_local_model_output(raw) or "..."

    except aiohttp.ClientConnectorError:
        return (
            f"Couldn't connect to LM Studio at {LOCAL_MODEL_ENDPOINT}. "
            "Is the local server started?"
        )
    except asyncio.TimeoutError:
        return f"Local model took too long to respond (timeout after {REQUEST_TIMEOUT_SECONDS}s)."
    except Exception as e:
        return f"Error talking to local model: {e}"
