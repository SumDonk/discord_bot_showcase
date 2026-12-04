# Optional local model (LM Studio + Kokoro)

This package adds a fully local text and voice path. Nothing here is required for the
main Gemini bot.

There are two ways to use it:

1. **Standalone bot** — run `python local_model/main.py` as a separate process with
   its own token.
2. **In-bot commands** — set `ENABLE_LOCAL_MODEL_PLUGIN=True` in the root `.env` and
   restart the main bot. The local commands below are then registered alongside the
   normal ones.

The main bot only imports this package when that flag is enabled. Even then, the heavy
speech dependencies are imported lazily, so a missing Kokoro install only affects the
voice commands.

## Requirements

- [LM Studio](https://lmstudio.ai/) with a chat model loaded and its local server
  running (default endpoint: `http://localhost:1234/v1/chat/completions`).
- Python 3.10+.
- FFmpeg on `PATH` for voice playback.
- Optional: Kokoro ONNX model files. The first speech request downloads them
  (~340 MB total) unless they already exist in `local_model/kokoro_models/`.

Install the local extras in a separate virtual environment:

```bash
python -m venv local_model/.venv
local_model/.venv/Scripts/pip install -r local_model/requirements.txt   # Windows
# source local_model/.venv/bin/activate && pip install -r local_model/requirements.txt  # macOS/Linux
```

## Configuration

Copy `local_model/.env.example` to `local_model/.env` for the standalone bot:

| Variable | Purpose |
|---|---|
| `DISCORD_TOKEN` | Token for the standalone bot. Use a different application from the main bot if both run at once. |
| `CHAT_CHANNEL_ID` | Comma-separated channel IDs where the standalone bot replies automatically. DMs are always enabled. |
| `LOCAL_MODEL_ENDPOINT` | LM Studio chat-completions URL. |
| `LOCAL_MODEL_NAME` | Pin a model. Leave blank to use whatever LM Studio currently has loaded. |
| `BOT_NAME` | Name used in the local persona and cleanup rules. |

When using the in-bot plugin, the root `LOCAL_MODEL_ENDPOINT` and
`LOCAL_MODEL_NAME` values are read from `config.py`.

## Commands

### In-bot plugin (`ENABLE_LOCAL_MODEL_PLUGIN=True`)

| Command | Description |
|---|---|
| `!hlocal <prompt>` / `!hl` | Text reply from the local model. |
| `/hailee_local <prompt>` | Slash version of the same. |
| `!localjoin` / `!lj` | Join your voice channel for local TTS. |
| `!localspeak <text>` / `!ls` | Generate local speech and play it. |
| `!localleave` / `!ll` | Disconnect the local voice session. |

### Standalone bot

| Command | Description |
|---|---|
| `!h <prompt>` / `!hailee` / `!ask` | Text reply from the local model. |
| `/hailee <prompt>` | Slash version. |
| `!join` / `!j` | Join your voice channel. |
| `!speak <text>` / `!s` | Generate speech and play it. |
| `!leave` / `!l` | Disconnect. |

## Notes

- The in-bot plugin deliberately shares `buddy_system.build_system_prompt()` with the
  Gemini path, so the local model uses the same personality and relationship state.
  Tool directives are omitted because this path does not implement function calling.
- The local voice path is separate from the Gemini Live bridge. Disconnect one before
  starting the other.
- Kokoro model weights are ignored by git and are never committed.
