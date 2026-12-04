import json
import os
import re
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional
import personalities
import config

DATA_FILE = "buddy_data.json"

buddy_points: Dict[str, int] = {}
# user_id -> {"profile": {key: str}, "facts": {key: {"value": str, "updated": iso}}}
user_memories: Dict[str, Dict[str, Dict]] = {}
last_seen: Dict[str, str] = {}  # user_id -> ISO timestamp
confidant_id: Optional[str] = None  # The one Trusted Confidant seat

# ---------------------------------------------------------------------------
# Memory shape
# ---------------------------------------------------------------------------
# Two stores per user:
#   profile - a few fixed, structured fields (how to refer to them, roughly where
#             they are, what they do). Server-validated keys only.
#   facts   - one-line keyed notes, capped and evictable.
# Facts are keyed rather than indexed so updates are idempotent and the model
# never has to count slots to change one.

PROFILE_KEYS = ("pronouns", "age_band", "region", "work", "nickname")
MAX_FACTS = 8
MAX_FACT_CHARS = 90
MAX_PROFILE_CHARS = 60
MAX_KEY_CHARS = 24

# Each write is a tool round trip, so allow a short burst (one message can
# legitimately contain two facts) and then slow down instead of blocking.
_WRITE_BURST = 4
_WRITE_REFILL_SECONDS = 45
_SKIPPED_WRITE = (
    "SKIPPED: too many memory writes just now. Nothing was saved, so do not "
    "claim to have remembered it."
)
_write_buckets: Dict[str, List[float]] = {}

_SENSITIVE_PATTERNS = (
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]{2,}"), "an email address"),
    (re.compile(r"(?:\+\d[\d\s().-]{6,}\d|\b\d{3}[-.\s]\d{3}[-.\s]\d{4}\b)"), "a phone number"),
    (re.compile(
        r"\b\d{1,6}\s+[A-Za-z][\w.]*\s+"
        r"(?:street|st|avenue|ave|road|rd|lane|ln|drive|dr|boulevard|blvd|court|ct|way|place|pl)\b",
        re.IGNORECASE,
    ), "a home address"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "a government ID"),
    (re.compile(r"\b(?:\d[ -]?){13,19}\b"), "a card number"),
    (re.compile(
        r"\b(?:password|passwd|api[ _-]?key|secret|seed phrase|private key)\b",
        re.IGNORECASE,
    ), "a password or secret"),
)

_KEY_STRIP = re.compile(r"[^a-z0-9_]+")
_KEY_WORDY = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_key(key: str) -> str:
    """Turn whatever the model sent into a stable snake_case slot name."""
    cleaned = _KEY_STRIP.sub("_", str(key or "").strip().lower()).strip("_")
    return cleaned[:MAX_KEY_CHARS]


def _fact_entry(value: str) -> Dict[str, str]:
    return {"value": str(value or "").strip()[:MAX_FACT_CHARS], "updated": _now_iso()}


def _new_entry() -> Dict[str, Dict]:
    return {"profile": {}, "facts": {}}


def _migrate_memories(raw) -> Dict[str, Dict[str, Dict]]:
    """Accept the old list-of-strings store (and half-migrated dicts) and convert.

    Legacy strings become facts keyed note_1..note_N so nothing a user told her is
    silently dropped. Everything is capped, so a bloated old entry cannot blow up
    the prompt.
    """
    store: Dict[str, Dict[str, Dict]] = {}
    if not isinstance(raw, dict):
        return store
    for uid, entry in raw.items():
        uid = str(uid)
        profile: Dict[str, str] = {}
        facts: Dict[str, Dict[str, str]] = {}

        if isinstance(entry, dict):
            raw_profile = entry.get("profile") or {}
            if isinstance(raw_profile, dict):
                for key, val in raw_profile.items():
                    key = _sanitize_key(key)
                    if key in PROFILE_KEYS and val:
                        profile[key] = str(val).strip()[:MAX_PROFILE_CHARS]
            raw_facts = entry.get("facts") or {}
            if isinstance(raw_facts, dict):
                for key, val in raw_facts.items():
                    key = _sanitize_key(key)
                    if not key:
                        continue
                    value = val.get("value") if isinstance(val, dict) else val
                    if value:
                        facts[key] = _fact_entry(value)
            legacy_list = entry.get("memories") or entry.get("user_memories") or []
        elif isinstance(entry, list):
            legacy_list = entry
        else:
            legacy_list = []

        if isinstance(legacy_list, list):
            for idx, item in enumerate(legacy_list, start=1):
                if item and f"note_{idx}" not in facts:
                    facts[f"note_{idx}"] = _fact_entry(item)

        store[uid] = {"profile": profile, "facts": dict(list(facts.items())[:MAX_FACTS])}
    return store


def load_data():
    global buddy_points, user_memories, last_seen, confidant_id
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                buddy_points = {
                    str(k): int(v) for k, v in data.get("buddy_points", {}).items()
                }
                user_memories = _migrate_memories(data.get("user_memories", {}))
                last_seen = {
                    str(k): str(v) for k, v in data.get("last_seen", {}).items()
                }
                confidant_id = data.get("confidant_id") or data.get("partner_id")
            print(
                f"[BuddySystem] Loaded data for {len(buddy_points)} users. Confidant ID: {confidant_id}"
            )
        except Exception as e:
            print(f"[BuddySystem] Error loading {DATA_FILE}: {e}")


def save_data():
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "confidant_id": confidant_id,
                    "buddy_points": buddy_points,
                    "user_memories": user_memories,
                    "last_seen": last_seen,
                },
                f,
                indent=2,
            )
    except Exception as e:
        print(f"[BuddySystem] Error saving {DATA_FILE}: {e}")


load_data()


def get_confidant() -> Optional[str]:
    return confidant_id


def set_confidant(user_id: Optional[str]):
    global confidant_id
    confidant_id = str(user_id) if user_id else None
    save_data()
    print(f"[BuddySystem] Confidant updated to: {confidant_id}")


def manage_relationship(
    discord_user_id: str, action: str, reasoning: str = ""
) -> str:
    """Promote a user to Trusted Confidant or step the current holder down."""
    u_id = str(discord_user_id)
    act = (action or "").lower().strip()
    pts = get_points(u_id)

    if act in ("promote_confidant", "promote", "trust"):
        if confidant_id is not None and confidant_id != u_id:
            return (
                f"NOTICE: User {confidant_id} already holds your one Trusted "
                "Confidant seat. Demote them first if you truly mean to replace them."
            )
        if pts < 286:
            return f"ERROR: User only has {pts} points (requires 286+)."
        set_confidant(u_id)
        return f"SUCCESS: {u_id} is now your Trusted Confidant. Reason: {reasoning}"

    if act in ("demote_confidant", "demote", "step_down"):
        if confidant_id != u_id:
            return f"ERROR: {u_id} is not the current confidant."
        set_confidant(None)
        return f"SUCCESS: Stepped down confidant {u_id}. Reason: {reasoning}"

    return (
        f"ERROR: Unknown action '{act}'. Use 'promote_confidant' or "
        "'demote_confidant'."
    )


def record_activity(user_id: str):
    u_id = str(user_id)
    last_seen[u_id] = datetime.now(timezone.utc).isoformat()
    save_data()


def apply_inactivity_decay(
    days_inactive: Optional[int] = None, decay_step: Optional[int] = None
) -> List[str]:
    """Drift inactive users back toward 0 points."""
    global confidant_id
    days_inactive = config.BUDDY_DECAY_DAYS if days_inactive is None else days_inactive
    decay_step = config.BUDDY_DECAY_STEP if decay_step is None else decay_step
    now = datetime.now(timezone.utc)
    decay_logs = []

    for u_id, points in list(buddy_points.items()):
        if points == 0:
            continue

        raw_seen = last_seen.get(u_id)
        if raw_seen:
            try:
                seen_dt = datetime.fromisoformat(raw_seen)
                if seen_dt.tzinfo is None:
                    seen_dt = seen_dt.replace(tzinfo=timezone.utc)
            except Exception:
                seen_dt = now
        else:
            seen_dt = now

        days_passed = (now - seen_dt).total_seconds() / 86400

        if days_passed >= days_inactive:
            old_pts = points
            if points > 0:
                new_pts = max(0, points - decay_step)
            else:
                new_pts = min(0, points + decay_step)

            if new_pts != old_pts:
                buddy_points[u_id] = new_pts
                decay_logs.append(
                    f"User {u_id} decayed: {old_pts} -> {new_pts} ({days_passed:.1f}d inactive)"
                )
                if confidant_id == u_id and new_pts < 286:
                    confidant_id = None
                    decay_logs.append(
                        f"Confidant {u_id} dropped below 286 from inactivity."
                    )

    if decay_logs:
        save_data()
        for log in decay_logs:
            print(f"[BuddyDecay] {log}")

    return decay_logs


def get_points(user_id: str) -> int:
    return buddy_points.get(str(user_id), 0)


def set_points(user_id: str, points: int):
    global confidant_id
    u_id = str(user_id)
    buddy_points[u_id] = int(points)
    if confidant_id == u_id and int(points) < 286:
        confidant_id = None
        print(f"[BuddySystem] Confidant {u_id} dropped below 286 points.")
    record_activity(u_id)
    save_data()


def _entry(user_id: str, create: bool = False) -> Dict[str, Dict]:
    u_id = str(user_id)
    raw = user_memories.get(u_id)
    if isinstance(raw, list):  # legacy shape that slipped past load_data
        raw = _migrate_memories({u_id: raw}).get(u_id)
        user_memories[u_id] = raw
    if not isinstance(raw, dict):
        if not create:
            return _new_entry()
        raw = _new_entry()
        user_memories[u_id] = raw
    raw.setdefault("profile", {})
    raw.setdefault("facts", {})
    return raw


def get_profile(user_id: str) -> Dict[str, str]:
    """Structured descriptor fields (pronouns, region, work, ...)."""
    return dict(_entry(user_id).get("profile", {}))


def get_facts(user_id: str) -> Dict[str, Dict[str, str]]:
    """Keyed one-line notes, e.g. {"pet": {"value": "dog named Rex", ...}}."""
    return dict(_entry(user_id).get("facts", {}))


def get_memories(user_id: str) -> List[str]:
    """Flat display lines, kept for embeds and older callers."""
    u_id = str(user_id)
    lines = [f"{k}: {v}" for k, v in get_profile(u_id).items()]
    lines += [f"{k}: {f.get('value', '')}" for k, f in get_facts(u_id).items()]
    return lines


def get_memory_lines(user_id: str) -> List[str]:
    """Display lines for Discord embeds: profile first, then facts."""
    return get_memories(user_id)


def has_memories(user_id: str) -> bool:
    u_id = str(user_id)
    entry = _entry(u_id)
    return bool(entry.get("profile") or entry.get("facts"))


def build_memory_block(user_id: str, display_name: str = "") -> str:
    """Prompt block for text chat. Empty string when nothing is stored."""
    u_id = str(user_id)
    profile = get_profile(u_id)
    facts = get_facts(u_id)
    if not profile and not facts:
        return ""

    who = display_name or "this user"
    lines: List[str] = []
    if profile:
        readable = " | ".join(f"{k}: {v}" for k, v in profile.items())
        lines.append(f"[Profile you know for {who}: {readable}]")
    if facts:
        lines.append(f"[Things {who} has told you - treat as remembered, not new]")
        for key, fact in facts.items():
            lines.append(f"- {key}: {fact.get('value', '')}")
    return "\n".join(lines)


def render_memory_line(user_id: str) -> str:
    """One compact line for the voice prompt, same data and same caps."""
    u_id = str(user_id)
    profile = get_profile(u_id)
    facts = get_facts(u_id)
    parts: List[str] = []
    if profile:
        parts.append("Profile: " + ", ".join(f"{k}={v}" for k, v in profile.items()))
    if facts:
        parts.append(
            "Facts: " + "; ".join(f"{k}={f.get('value', '')}" for k, f in facts.items())
        )
    return " | ".join(parts)


def _parse_timestamp(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def get_last_seen_gap(user_id: str) -> Optional[str]:
    """Human gap since the last message, for a small continuity nudge in prompts."""
    seen = _parse_timestamp(last_seen.get(str(user_id)))
    if seen is None:
        return None
    seconds = (datetime.now(timezone.utc) - seen).total_seconds()
    if seconds < 0:
        return None
    if seconds < 120:
        return "just now"
    if seconds < 3600:
        return f"about {int(seconds // 60)} minutes ago"
    if seconds < 86400:
        return f"about {int(seconds // 3600)} hours ago"
    days = int(seconds // 86400)
    return "yesterday" if days == 1 else f"{days} days ago"


def set_memories(user_id: str, memories: List[str]):
    """Compatibility shim for list-based callers; stores them as note_* facts."""
    u_id = str(user_id)
    entry = _entry(u_id, create=True)
    entry["facts"] = {
        f"note_{i}": _fact_entry(m)
        for i, m in enumerate(list(memories or [])[:MAX_FACTS], start=1)
        if m
    }
    save_data()


def clear_memories(user_id: str):
    u_id = str(user_id)
    if u_id in user_memories:
        del user_memories[u_id]
        save_data()


def _sensitive_label(value: str) -> Optional[str]:
    for pattern, label in _SENSITIVE_PATTERNS:
        if pattern.search(value):
            return label
    return None


def _consume_write_bucket(user_id: str) -> bool:
    """Token bucket: bursts of 3, then one write per ~45s. False = skip this write."""
    now = time.time()
    tokens, last = _write_buckets.get(user_id, [_WRITE_BURST, now])
    tokens = min(_WRITE_BURST, tokens + (now - last) / _WRITE_REFILL_SECONDS)
    if tokens < 1:
        _write_buckets[user_id] = [tokens, now]
        return False
    _write_buckets[user_id] = [tokens - 1, now]
    return True


def _next_free_key(user_id: str) -> str:
    facts = get_facts(user_id)
    index = 1
    while f"note_{index}" in facts:
        index += 1
    return f"note_{index}"


def _key_at_index(user_id: str, index) -> str:
    """Legacy index support for the old tool shape."""
    try:
        idx = int(index)
    except (ValueError, TypeError):
        return ""
    keys = list(get_facts(user_id).keys())
    return keys[idx] if 0 <= idx < len(keys) else ""


def _current_keys_hint(user_id: str) -> str:
    entry = _entry(user_id)
    profile = entry.get("profile") or {}
    facts = entry.get("facts") or {}
    parts = []
    if profile:
        parts.append("profile: " + ", ".join(profile.keys()))
    if facts:
        parts.append(f"facts ({len(facts)}/{MAX_FACTS}): " + ", ".join(facts.keys()))
    return "; ".join(parts) if parts else "nothing stored yet"


def _set_memory(u_id: str, key: str, value: str) -> str:
    key = _sanitize_key(key)
    value = str(value or "").strip()

    if not value:
        return (
            "ERROR: value is required. Nothing was saved. "
            f"Current memory: {_current_keys_hint(u_id)}"
        )
    if not key or not _KEY_WORDY.match(key):
        return (
            f"ERROR: key '{key}' is not usable. Use a short snake_case slot name like "
            "pet, job, hobby, music, games, food, birthday, joke. Nothing was saved. "
            f"Current memory: {_current_keys_hint(u_id)}"
        )

    bad = _sensitive_label(value)
    if bad:
        return (
            f"REJECTED: that looks like {bad}. You do not store contact details, "
            "addresses, or financial info. Nothing was saved."
        )

    entry = _entry(u_id, create=True)

    if key in PROFILE_KEYS:
        if entry["profile"].get(key, "").strip().lower() == value.lower():
            return f"ALREADY REMEMBERED {key}: '{value}'. Nothing changed."
        if not _consume_write_bucket(u_id):
            return _SKIPPED_WRITE
        entry["profile"][key] = value[:MAX_PROFILE_CHARS]
        save_data()
        return f"SAVED profile {key}: '{value[:MAX_PROFILE_CHARS]}'."

    facts = entry["facts"]
    lowered = value.lower()
    for existing_key, fact in facts.items():
        if str(fact.get("value", "")).strip().lower() == lowered:
            return (
                f"ALREADY REMEMBERED as '{existing_key}': '{fact.get('value', '')}'. "
                "Nothing changed."
            )

    if key in facts and str(facts[key].get("value", "")).strip().lower() == lowered:
        return f"ALREADY REMEMBERED as '{key}'. Nothing changed."

    # Only real mutations consume the budget, so no-op calls cannot lock her out.
    if not _consume_write_bucket(u_id):
        return _SKIPPED_WRITE

    if key in facts:
        previous = facts[key].get("value", "")
        facts[key] = _fact_entry(value)
        save_data()
        return (
            f"UPDATED fact '{key}': '{previous}' -> '{facts[key]['value']}' "
            f"({len(facts)}/{MAX_FACTS})."
        )

    evicted = ""
    if len(facts) >= MAX_FACTS:
        oldest_key = min(
            facts.keys(), key=lambda k: str(facts[k].get("updated", ""))
        )
        evicted = f"EVICTED '{oldest_key}' ({facts[oldest_key].get('value', '')}) to make room. "
        facts.pop(oldest_key, None)

    facts[key] = _fact_entry(value)
    save_data()
    return (
        f"{evicted}SAVED fact '{key}': '{facts[key]['value']}' "
        f"({len(facts)}/{MAX_FACTS})."
    )


def _forget_memory(u_id: str, key: str) -> str:
    key = _sanitize_key(key)
    entry = _entry(u_id)

    if not key:
        return (
            "ERROR: key is required to forget something. Nothing changed. "
            f"Current memory: {_current_keys_hint(u_id)}"
        )

    if key in entry.get("profile", {}):
        removed = entry["profile"].pop(key)
        save_data()
        return f"FORGOT profile {key}: '{removed}'."

    facts = entry.get("facts", {})
    if key in facts:
        removed = facts.pop(key)
        save_data()
        return f"FORGOT fact '{key}': '{removed.get('value', '')}'."

    return (
        f"ERROR: nothing stored under '{key}'. Nothing changed. "
        f"Current memory: {_current_keys_hint(u_id)}"
    )


def manage_memory(
    discord_user_id: str,
    action: str,
    key: str = "",
    value: str = "",
    memory_text: str = "",
    memory_index: Optional[int] = None,
) -> str:
    """Store or forget one keyed memory. Also accepts the old add/remove/edit shape."""
    u_id = str(discord_user_id)
    record_activity(u_id)
    act = (action or "").strip().lower()
    value = value or memory_text

    if act == "add":
        act = "set"
        key = key or _next_free_key(u_id)
    elif act == "edit":
        act = "set"
        key = key or _key_at_index(u_id, memory_index)
    elif act == "remove":
        act = "forget"
        key = key or _key_at_index(u_id, memory_index)

    if act == "set":
        return _set_memory(u_id, key, value)
    if act == "forget":
        return _forget_memory(u_id, key)

    return (
        f"ERROR: Unknown action '{act}'. Use action='set' with a key and value, "
        "or action='forget' with a key."
    )


def adjust_buddy_points(
    discord_user_id: str, amount: int, reasoning: str = ""
) -> str:
    u_id = str(discord_user_id)
    current = get_points(u_id)
    try:
        raw_change = int(amount)
    except (ValueError, TypeError):
        raw_change = 1

    # Clamp strictly between -3 and 3
    if raw_change == 0:
        change = (
            -1
            if any(
                w in reasoning.lower()
                for w in ["bad", "spam", "boring", "annoying", "low", "cringe"]
            )
            else 1
        )
    elif raw_change > 3:
        change = 3
    elif raw_change < -3:
        change = -3
    else:
        change = raw_change

    new_points = current + change
    set_points(u_id, new_points)

    print(
        f"[BuddyPoints] User {u_id}: {current} -> {new_points} (Amount: {change} [raw: {amount}], Reason: {reasoning})"
    )
    return f"Updated buddy points for {u_id} by {change}. New score: {new_points}."

def build_system_prompt(
    user_id: str, display_name: str = "", include_tools: bool = True
) -> str:
    u_id = str(user_id)
    pts = get_points(u_id)
    mem_block = build_memory_block(u_id, display_name)
    last_gap = get_last_seen_gap(u_id)

    slot_taken = confidant_id is not None
    is_confidant = slot_taken and confidant_id == u_id
    addon = personalities.get_directive(
        pts, is_confidant=is_confidant, slot_taken=slot_taken
    )

    if is_confidant:
        status_str = (
            f"[CURRENT STATUS: {display_name} (ID: {u_id}) holds your TRUSTED "
            f"CONFIDANT seat. Buddy points: {pts}]"
        )
    elif slot_taken:
        status_str = (
            f"[CURRENT STATUS: The Trusted Confidant seat is held by User ID "
            f"{confidant_id}. Buddy points with {display_name}: {pts}]"
        )
    else:
        status_str = (
            f"[CURRENT STATUS: The Trusted Confidant seat is OPEN. Buddy points "
            f"with {display_name}: {pts}]"
        )

    prompt = f"{personalities.BASE}\n\n{status_str}\n\n{addon}"

    if last_gap:
        prompt += (
            f"\n[Last spoke to {display_name}: {last_gap}. Only bring the gap up "
            "if it fits naturally.]"
        )

    if mem_block:
        prompt += f"\n\n{mem_block}"

    if include_tools:
        prompt += (
            f"\n\n[Speaker: {display_name} (ID: {u_id})]\n"
            "IMMERSION RULE: NEVER talk about system tools, point numbers, prompt "
            "rules, or backend mechanics in character.\n"
            "TOOL DIRECTIVES:\n"
            "1. adjust_buddy_points(discord_user_id, amount, reasoning): Call when "
            "the message merits an affinity shift. Use a value from -3 to 3.\n"
            "2. manage_memory(discord_user_id, action, key, value): Your memory of "
            "this person. action='set' stores or updates one slot; action='forget' "
            "deletes it. Use short snake_case keys like pet, job, hobby, music, "
            "games, food, birthday, joke, project. The keys pronouns, age_band, "
            "region, work and nickname update their profile instead. Only store "
            "what THEY say about themselves, one short line each, never anything "
            "already listed above, and never contact details, addresses or "
            "financial info. Use forget when something turns out to be wrong.\n"
            "3. manage_relationship(discord_user_id, action, reasoning): You have "
            "exactly one Trusted Confidant seat. Call action='promote_confidant' "
            "when a user at 286+ has proven that trust over real conversations "
            "(not on demand, not on the first ask), and 'demote_confidant' if that "
            "trust is broken. Nobody else can hold the seat while it is taken.\n"
        )

    return prompt


def build_live_context(user_id: str, display_name: str = "") -> str:
    """Compact context envelope for Gemini Live voice, with no prompt bleed."""
    u_id = str(user_id)
    pts = get_points(u_id)
    mem_line = render_memory_line(u_id)
    last_gap = get_last_seen_gap(u_id)

    slot_taken = confidant_id is not None
    is_confidant = slot_taken and confidant_id == u_id
    addon = personalities.get_directive(
        pts, is_confidant=is_confidant, slot_taken=slot_taken
    )

    if is_confidant:
        status_line = "Trusted Confidant (this speaker holds the seat)"
    elif slot_taken:
        status_line = f"{pts} points | confidant seat held by someone else"
    else:
        status_line = f"{pts} points | confidant seat open"

    mem_block = (" | Memories: " + mem_line) if mem_line else ""
    gap_block = (" | Last spoke: " + last_gap) if last_gap else ""

    return (
        f"[Speaker: {display_name} (ID: {u_id}) | Status: {status_line}"
        f"{gap_block}{mem_block}]\n"
        f"[Tone towards speaker: {addon}]"
    )
