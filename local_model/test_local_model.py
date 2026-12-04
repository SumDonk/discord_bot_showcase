"""Smoke test: LM Studio text path only. Run with LM Studio's server started.

    python local_model/test_local_model.py

Uses the shared local_ai engine, so it exercises the same code path the bot does.
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import local_ai  # noqa: E402


async def main():
    print("=" * 52)
    print("  Local model test (LM Studio via local_ai)")
    print(f"  endpoint: {local_ai.LOCAL_MODEL_ENDPOINT}")
    print(f"  pinned model: {local_ai.LOCAL_MODEL_NAME or '(auto-detect)'}")
    print("=" * 52)

    prompt = os.environ.get("TEST_PROMPT", "What are you doing today?")
    print(f"\n[Tester]: {prompt}\n")

    start = time.time()
    reply = await local_ai.generate_local_reply(prompt, author_name="Tester")
    elapsed_ms = (time.time() - start) * 1000

    print("-" * 50)
    print(f"{local_ai.BOT_NAME}: {reply}")
    print("-" * 50)
    print(f"  round trip: {elapsed_ms:.0f} ms")

    if reply.startswith(("LM Studio error", "Couldn't connect", "Error talking")):
        print("\nRESULT: FAIL - the engine returned an error string instead of a reply.")
        return 1

    # Persona rules from local_personalities: no name prefix, no roleplay asterisks.
    problems = []
    if reply.lower().startswith(local_ai.BOT_NAME.lower()):
        problems.append("reply starts with her own name (speaker tag leaked)")
    if "*" in reply:
        problems.append("reply contains asterisks (roleplay actions leaked)")
    if len(reply) > 400:
        problems.append(f"reply is {len(reply)} chars, persona says 3-4 sentences")

    if problems:
        print("\nRESULT: WARN - reachable, but output breaks the persona rules:")
        for p in problems:
            print(f"  - {p}")
        return 0

    print("\nRESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
