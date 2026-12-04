"""Smoke test: full local voice pipeline (LM Studio -> Kokoro -> .wav), timed.

    python local_model/test_local_voice_pipeline.py

Both stages go through the shared engines, so a pass here means the real !speak /
!localspeak path works. Set SPEAK_HERS=1 to also hear nothing (it only writes a file);
no Discord connection is involved.
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import local_ai           # noqa: E402
import local_tts_engine   # noqa: E402

PROMPT = (
    f"Hey {local_ai.BOT_NAME}, I'm thinking of going hiking in the Columbia River Gorge. "
    "What should I watch out for?"
)


async def main():
    print("=" * 52)
    print("  Local voice pipeline: LM Studio + Kokoro")
    print("=" * 52)
    print(f"[input] Tester: {PROMPT}\n")

    # 1) text
    t0 = time.time()
    reply = await local_ai.generate_local_reply(PROMPT, author_name="Tester")
    text_ms = (time.time() - t0) * 1000

    if reply.startswith(("LM Studio error", "Couldn't connect", "Error talking")):
        print(f"[1/2] text stage FAILED: {reply}")
        return 1

    print(f"[1/2] text    {text_ms:.0f} ms")
    print(f"      spoken: \"{reply}\"\n")

    # 2) speech
    t1 = time.time()
    try:
        wav = await asyncio.to_thread(local_tts_engine.synthesize_to_wav, reply)
    except Exception as e:
        print(f"[2/2] TTS FAILED: {e}")
        return 1
    tts_ms = (time.time() - t1) * 1000

    size = os.path.getsize(wav) if os.path.exists(wav) else 0
    out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")
    os.makedirs(out_dir, exist_ok=True)
    keep = os.path.join(out_dir, "pipeline_sample.wav")
    os.replace(wav, keep)

    print(f"[2/2] speech  {tts_ms:.0f} ms  ({size:,} bytes)")
    print(f"      saved   {keep}")
    print(f"\ntotal pipeline: {text_ms + tts_ms:.0f} ms")
    print("\nRESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
