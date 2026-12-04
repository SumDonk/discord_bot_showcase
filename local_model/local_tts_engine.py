"""Kokoro-82M ONNX text-to-speech for the optional local voice path.

kokoro_onnx and soundfile are imported lazily inside functions, so importing this
module on a machine without those dependencies is harmless. Only an actual speech
attempt fails, with a message explaining what to install.
"""
import os
import re
import tempfile
import urllib.request

BOT_NAME = os.getenv("BOT_NAME", "Hailee")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Weights live next to this file but are NOT committed (see .gitignore). If they are
# missing, download_files_if_needed() fetches them from the kokoro-onnx releases.
MODEL_DIR = os.path.join(BASE_DIR, "kokoro_models")
MODEL_FILE = os.path.join(MODEL_DIR, "kokoro-v1.0.onnx")
VOICES_FILE = os.path.join(MODEL_DIR, "voices-v1.0.bin")

MODEL_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx"
VOICES_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"

DEFAULT_VOICE = "af_heart"
DEFAULT_SPEED = 1.0

_kokoro_instance = None

INSTALL_HINT = "kokoro-onnx/soundfile are not installed. Run: pip install -r local_model/requirements.txt"


def download_files_if_needed():
    """Fetch the Kokoro model (~310 MB) and voices (~27 MB) if not already present."""
    os.makedirs(MODEL_DIR, exist_ok=True)

    if not os.path.exists(MODEL_FILE):
        print(f"[LocalTTS] Downloading Kokoro ONNX model to {MODEL_FILE}...")
        urllib.request.urlretrieve(MODEL_URL, MODEL_FILE)
        print("[LocalTTS] Model download complete.")

    if not os.path.exists(VOICES_FILE):
        print(f"[LocalTTS] Downloading Kokoro voices to {VOICES_FILE}...")
        urllib.request.urlretrieve(VOICES_URL, VOICES_FILE)
        print("[LocalTTS] Voices download complete.")


def get_kokoro_engine():
    """Initialize and return the Kokoro singleton."""
    global _kokoro_instance

    if _kokoro_instance is None:
        try:
            from kokoro_onnx import Kokoro
        except ImportError as e:
            raise RuntimeError(INSTALL_HINT) from e

        download_files_if_needed()
        print("[LocalTTS] Initializing Kokoro ONNX TTS engine...")
        _kokoro_instance = Kokoro(MODEL_FILE, VOICES_FILE)
        print("[LocalTTS] Kokoro engine loaded.")

    return _kokoro_instance


def clean_text_for_speech(text: str) -> str:
    """Prepare raw model output for speech: no tags, emojis, URLs, or markdown."""
    if not text:
        return ""

    cleaned = re.sub(
        rf"^(?:\[?{re.escape(BOT_NAME)}\]?|\*?{re.escape(BOT_NAME)}\*?)"
 r"(?:\s*(?:says|replies|said))?:\s*",
        "",
        text.strip(),
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"<@!?\d+>", "", cleaned)
    cleaned = re.sub(r"<:\w+:\d+>", "", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"\*[^*]+\*", "", cleaned)
    cleaned = re.sub(r"[*_`#~]", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    return cleaned


def synthesize_to_wav(text: str, voice: str = DEFAULT_VOICE, speed: float = DEFAULT_SPEED) -> str:
    """Synthesize speech to a temp .wav and return its path.

    Caller owns the file and must delete it after playback (both entrypoints do this in
    their playback `after` callback).
    """
    try:
        import soundfile as sf
    except ImportError as e:
        raise RuntimeError(INSTALL_HINT) from e

    engine = get_kokoro_engine()

    cleaned_text = clean_text_for_speech(text) or "..."

    samples, sample_rate = engine.create(cleaned_text, voice=voice, speed=speed, lang="en-us")

    temp_wav = tempfile.NamedTemporaryFile(delete=False, suffix=".wav")
    temp_path = temp_wav.name
    temp_wav.close()

    sf.write(temp_path, samples, sample_rate)
    return temp_path
