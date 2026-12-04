"""Smoke test: Kokoro voices + latency, no LM Studio needed.

    python local_model/test_local_tts.py

Writes the samples to local_model/output/ (gitignored). If kokoro_models/ is empty
the shared engine downloads ~337 MB on first run.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import local_tts_engine  # noqa: E402

SAMPLE_TEXT = (
    "Honestly, birds are literally dinosaurs. "
    "Looking at a crow in Oregon is basically like watching a miniature velociraptor."
)

# Female voices shipped with Kokoro-82M v1.0.
TEST_VOICES = ["af_sarah", "af_nicole", "af_bella", "af_heart", "af_sky", "af_alloy"]


def main():
    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")
    os.makedirs(out_dir, exist_ok=True)

    print("=" * 52)
    print("  Kokoro TTS voice comparison")
    print(f"  model dir: {local_tts_engine.MODEL_DIR}")
    print("=" * 52)

    init_start = time.time()
    engine = local_tts_engine.get_kokoro_engine()
    print(f"[init] engine loaded in {(time.time() - init_start) * 1000:.0f} ms\n")

    print(f'Sample: "{SAMPLE_TEXT}"\n')

    failures = []
    for voice in TEST_VOICES:
        start = time.time()
        samples, sample_rate = engine.create(
            SAMPLE_TEXT, voice=voice, speed=1.0, lang="en-us"
        )
        elapsed_ms = (time.time() - start) * 1000
        duration_s = len(samples) / sample_rate
        rtf = elapsed_ms / (duration_s * 1000) if duration_s else float("inf")

        out_path = os.path.join(out_dir, f"tts_test_{voice}.wav")
        try:
            wav = local_tts_engine.synthesize_to_wav(SAMPLE_TEXT, voice=voice)
            os.replace(wav, out_path)
        except Exception as e:
            print(f"  [{voice}] FAILED: {e}")
            failures.append(voice)
            continue

        print(f"[{voice}]")
        print(f"   generation : {elapsed_ms:.0f} ms")
        print(f"   audio      : {duration_s:.2f} s")
        print(f"   RTF        : {rtf:.2f}x  {'(faster than realtime)' if rtf < 1 else ''}")
        print(f"   saved      : {out_path}\n")

    if failures:
        print(f"RESULT: FAIL - {len(failures)} voice(s) errored: {failures}")
        return 1

    print("RESULT: PASS - all voices synthesized.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
