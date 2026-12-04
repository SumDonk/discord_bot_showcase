# Discord AI Bot Showcase

A multimodal Discord bot built around **Google Gemini**, with long-term per-user
memory, a points-based affinity system, Gemini Live voice chat, community minigames,
and optional local-model support through LM Studio.

The project is intentionally small and hackable: behavior lives in a handful of Python
modules, identity lives in `personalities.py`, and runtime settings live in
`config.py` plus `.env`.

---

## Features

- **Conversational AI** — Gemini text, image, video, and YouTube-link understanding.
- **Persistent affinity** — per-user points, automatic inactivity decay, Discord role
  rewards, and a single platonic **Trusted Confidant** seat.
- **Structured memory** — a small profile (pronouns, region, work, nickname, age band)
  plus up to eight keyed facts per user. Memories are stored locally in JSON and can be
  edited or cleared by their owner.
- **Gemini Live voice** — bidirectional audio in a Discord voice channel, with a text
  fallback through `!speak`.
- **Engine routing** — Gemini by default, OpenRouter as an alternate cloud path, or a
  local OpenAI-compatible endpoint (LM Studio). `/setmodel` switches the engine for
  `/hailee` at runtime.
- **Optional offline package** — `local_model/` adds a standalone LM Studio bot and
  optional in-bot commands, including Kokoro ONNX text-to-speech.
- **Community tools** — timeout roulette, birthday announcements, moderation logs, and
  a few small Easter eggs.
- **Resilient Gemini calls** — model fallback on rate limits/saturation, short-lived
  cooldowns, and a repair turn for malformed tool-call replies.

---

## Requirements

- **Python 3.10+** (3.13+ also works; `audioop-lts` is installed from requirements).
- **FFmpeg** on `PATH` for voice and video processing.
  - Windows: `winget install Gyan.FFmpeg`
  - macOS: `brew install ffmpeg`
  - Linux: `sudo apt install ffmpeg`
- A Discord application and bot token from the
  [Discord Developer Portal](https://discord.com/developers/applications).
- A Gemini API key from [Google AI Studio](https://aistudio.google.com/).

The bot requests all Discord intents. Enable **Message Content** and **Server Members**
in the Developer Portal, and invite it with the `bot` and `applications.commands`
scopes. Administrator permission is the simplest way to cover role management,
timeouts, and moderation logging; grant only the permissions you actually use in a
production server.

---

## Quickstart

```bash
git clone <your-repository-url>
cd <your-repository>

python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
```

Fill in at least:

```ini
DISCORD_TOKEN=your_discord_bot_token
GEMINI_API_KEY=your_gemini_api_key
```

Then start the bot:

```bash
python main.py
```

`main.py` performs a preflight check and refuses to start if the two required
credentials are missing or still set to their placeholder values.

### First-run checklist

1. Invite the bot to a test server.
2. Send it a DM, reply to one of its messages, or mention it.
3. Optionally add a channel to `AI_CHANNEL_IDS` in `config.py` so it joins ordinary
   conversation there.
4. Run `/buddypoints` to confirm slash commands synced.

---

## Configuration

### `.env` — credentials and deployment-specific IDs

| Variable | Required | Purpose |
|---|---|---|
| `DISCORD_TOKEN` | yes | Bot token. |
| `GEMINI_API_KEY` | yes | Gemini API key. |
| `OPENROUTER_API_KEY` | no | Enables the OpenRouter engine. |
| `ADMIN_USER_ID` | no | One user who gets admin commands outside a server. Guild administrators always get them. |
| `BIRTHDAY_CHANNEL_ID` | no | Daily birthday announcements. |
| `DELETION_LOG_CHANNEL_ID` | no | Deleted-message audit log. |
| `MODERATION_LOG_CHANNEL_ID` | no | Edited-message audit log. |
| `NICKNAME_ALERT_CHANNEL_ID` | no | Nickname-change alerts and restoration. |
| `PRIMARY_ENGINE` | no | `gemini`, `openrouter`, or `local`. |
| `OPENROUTER_MODEL` | no | OpenRouter model ID. |
| `LOCAL_MODEL_ENDPOINT` | no | OpenAI-compatible local endpoint. |
| `LOCAL_MODEL_NAME` | no | Pin a local model; blank auto-detects. |
| `DEBUG_BOT` | no | `1`/`true` enables diagnostic footers on errors. |

Never commit `.env`. It is already listed in `.gitignore`.

### `config.py` — behavior and identity

- `BOT_NAME` (display and error labels) / `COMMAND_PREFIX`
- `ENABLE_BUDDY_SYSTEM`, `ENABLE_ROLE_SYNC`, `ENABLE_VOICE_BRIDGE`,
  `ENABLE_BIRTHDAYS`, `ENABLE_MOD_LOGS`, `ENABLE_LOCAL_MODEL_PLUGIN`
- `AI_CHANNEL_IDS` — channels where the bot replies without a mention
- `BUDDY_ROLES`, `BUDDY_DECAY_DAYS`, `BUDDY_DECAY_STEP`
- `GEMINI_MODELS` / `WHOIS_MODELS` — ordered fallback chains
- `GEMINI_LIVE_MODEL` / `GEMINI_LIVE_VOICE`
- `PRIMARY_ENGINE`, `OPENROUTER_MODEL`, `LOCAL_MODEL_ENDPOINT`, `LOCAL_MODEL_NAME`

The Gemini model IDs in `config.py` are current examples. Model availability depends
on your API key and region; check the
[Gemini model list](https://ai.google.dev/gemini-api/docs/models) and update the chains
if a model is retired.

### `personalities.py` — the character

`BASE` defines the core voice. Tier add-ons and the Trusted Confidant prompt are
combined by `buddy_system.build_system_prompt()`. Replace them with your own character.
The shipped prompts use Hailee's name, so update any remaining name references if you
rename the bot.

The affinity model is **platonic by default**. The top tier is a trusted confidant, not
a romantic partner. Romance and anime-specific persona variants are intentionally not
included in this showcase.

---

## Commands

### Conversational and AI

| Command | Description |
|---|---|
| `!hailee <text>` / `!h <text>` | Ask the selected engine for a reply. |
| `/hailee <text>` | Slash version of the same. |
| `!hailee2 <text>` / `/hailee2 <text>` | Force the OpenRouter engine for one message. |
| `/whois [member]` | Summarize a member from recent channel history. |
| `/logic-check <text>` | Critically examine the reasoning in a statement. |
| `/setmodel <engine>` | *(Admin)* Switch the engine used by `/hailee`; persisted to `model_settings.json`. |
| `/debug` | *(Admin)* Toggle diagnostic output (`on`, `off`, or `status`). |

### Buddy system

| Command | Description |
|---|---|
| `/buddypoints [member]` | Show points, tier, and last-seen gap; the member or an admin also sees stored memories. With no member, show the leaderboard. |
| `/setpoints <member> <points>` | *(Admin)* Set a member's points. |
| `/addmemory <member> <key> <value>` | *(Admin)* Store one keyed fact. Profile keys: `pronouns`, `age_band`, `region`, `work`, `nickname`. |
| `/clearmemories [member]` | Clear your own memories. Admins may target another member. |

The AI can also write memories and adjust points through tools, within a per-user write
budget. Sensitive data (addresses, contact details, financial information) is rejected
before it reaches disk.

### Voice

| Command | Description |
|---|---|
| `!join` | Join your voice channel and start the Gemini Live bridge. |
| `!speak <text>` / `!s <text>` | Send text to the live session and have the bot speak it. |
| `!leave` | Stop the bridge and disconnect. |

### Community

| Command | Description |
|---|---|
| `/iwanttoplayagame <member>` | 50/50 timeout roulette. |
| `/shutup <member>` | Seven-second timeout. |
| `/heat_riser` | Increase the automatic-timeout cooldown multiplier. |

The bot also reacts to a few plain-text triggers such as `flop`, `overwatch`, and
`swag`. Example media files live in `videos/` and `images/`.

---

## How replies are triggered

The bot responds when any of these is true:

- the message is in a DM;
- the channel ID is listed in `AI_CHANNEL_IDS`;
- the message is a Discord reply to one of the bot's messages;
- the bot is mentioned.

Commands are processed first and never sent to the conversational model. Images,
videos, and YouTube links are analyzed only in those same allowed conversations, which
keeps the bot from replying to every attachment in a busy server.

---

## Memory and affinity data

Runtime state is written next to the code:

- `buddy_data.json` — points, last-seen timestamps, the confidant seat, profiles, and
  keyed facts.
- `model_settings.json` — the runtime engine selection made with `/setmodel`.

Both are gitignored. They are plain JSON, not encrypted. Memories are shown only to
their owner (or an administrator) in `/buddypoints`. Treat the files as personal data:
back them up if you care about continuity, and delete them if a user asks you to erase
their history.

Points decay toward zero after `BUDDY_DECAY_DAYS` of inactivity. Role sync runs after
commands and daily with the decay task. The bot only manages roles it can see and only
when `ENABLE_ROLE_SYNC` is true.

---

## Optional local model

`local_model/` is an independent, optional package. It provides:

- a standalone offline Discord bot (`python local_model/main.py`);
- optional in-bot commands (`!hlocal`, `/hailee_local`, `!localjoin`,
  `!localspeak`, `!localleave`) when `ENABLE_LOCAL_MODEL_PLUGIN=True`;
- a shared LM Studio transport and Kokoro ONNX text-to-speech.

It is not installed by the root requirements. See
[`local_model/README.md`](local_model/README.md) for setup, model downloads, and
configuration.

---

## Project layout

```text
main.py                 entrypoint + credential preflight
bot.py                  Discord events, commands, media routing, moderation handlers
ai_stuff.py             Gemini/Interactions API, tools, voice bridge, AI commands
engines.py              Gemini / OpenRouter / local routing + engine settings
buddy_system.py         points, profiles, facts, confidant seat, prompt assembly
personalities.py        character text and affinity tiers
config.py               feature toggles, channels, roles, model chains
responses.py            small non-AI chat reactions and example media
fun.py                  birthday helpers and media utilities
kickmenu.py             timeout-roulette UI
yt_dl.py                YouTube download helper
interaction_cache.py    small TTL cache used by the AI layer
local_model/            optional LM Studio + Kokoro package
```

---

## Deployment notes

This showcase does not include Docker or Fly.io configuration. Run it on any host that
provides Python, FFmpeg, and a persistent filesystem for the JSON state. If you
containerize it, mount a volume for `buddy_data.json` and `model_settings.json`, and
pass secrets through the environment rather than baking them into the image.

For a public deployment, review the moderation commands, the automatic-timeout Easter
egg, and the amount of channel history `/whois` reads before enabling them for a large
server.

---

## License

MIT License. Use, modify, and share it freely.
