#!/usr/bin/env python3
"""SEED novel state validator. Zero dependencies, deterministic.

Usage: python3 validate_state.py state.json [--strict]
Exit 0 = no fatal errors, 1 = fatal errors (or warnings under --strict),
2 = unreadable input.

Malformed input is reported as FATAL lines, never as a traceback:
a validator that crashes on the state it was meant to check has failed
at its only job.
"""
import json
import re
import sys
from collections import Counter

STATUSES = ("candidate", "draft", "canon", "branch", "retired")
THREAD_STATUSES = ("open", "paid", "abandoned", "branch")
DECISION_FALLBACKS = ("pause", "keep_ambiguous", "use_default")
# Ways a dead character may legitimately appear without acting in the present.
NON_PRESENT_MODES = ("flashback", "dream", "memory", "recording", "message")
LIST_FIELDS = (
    "world_facts", "characters", "active_conflicts", "revealed_secrets",
    "open_threads", "threads", "forbidden_changes",
    "author_decisions_needed", "actions", "timeline",
)

_CHAPTER_RE = re.compile(r"^C0*(\d+)$", re.IGNORECASE)


def chapter_number(value):
    """'C012' -> 12; anything else -> None (ordering unknown, not guessed)."""
    if isinstance(value, str):
        m = _CHAPTER_RE.match(value.strip())
        if m:
            return int(m.group(1))
    return None


def validate(data):
    """Return (fatal, warn) lists of messages for a parsed state object."""
    fatal, warn = [], []

    if not isinstance(data, dict):
        return ["top level must be an object"], warn

    for key in ("chapter_id", "version", "status"):
        if not data.get(key):
            fatal.append(f"missing required field: {key}")

    status = data.get("status")
    if status not in STATUSES:
        fatal.append(f"invalid status: {status!r}")
    confirmed = data.get("confirmed_by_author")
    if confirmed is not None and not isinstance(confirmed, bool):
        fatal.append("confirmed_by_author must be true or false")
    if status == "canon" and confirmed is not True:
        fatal.append("canon requires confirmed_by_author=true")

    lists = {}
    for field in LIST_FIELDS:
        value = data.get(field, [])
        if not isinstance(value, list):
            fatal.append(f"{field} must be a list")
            value = []
        lists[field] = value

    # --- characters -----------------------------------------------------
    characters = []
    for entry in lists["characters"]:
        if not isinstance(entry, dict):
            fatal.append("character entry must be an object")
            continue
        if not entry.get("name"):
            fatal.append("character missing name")
            continue
        characters.append(entry)
    names = [c["name"] for c in characters]
    for name, count in Counter(names).items():
        if count > 1:
            warn.append(f"duplicate character entry: {name}")
    char_ids = [c["id"] for c in characters if c.get("id")]
    for cid, count in Counter(char_ids).items():
        if count > 1:
            fatal.append(f"duplicate character id: {cid}")
    known_names = set(names)
    dead = {c["name"] for c in characters if c.get("alive") is False}

    # --- world facts: unconfirmed material must not sit inside canon ----
    for fact in lists["world_facts"]:
        if not isinstance(fact, dict):
            continue  # plain-string facts carry no status to check
        fstatus = fact.get("status")
        label = fact.get("id") or fact.get("fact") or "?"
        if fstatus is not None and fstatus not in STATUSES:
            fatal.append(f"world_fact {label} invalid status: {fstatus!r}")
        if fstatus == "canon" and fact.get("confirmed_by_author") is not True:
            fatal.append(f"world_fact {label} is canon without author confirmation")
        if status == "canon" and fstatus in ("candidate", "branch"):
            fatal.append(f"{fstatus} world_fact {label} pollutes canon state")

    # --- threads ---------------------------------------------------------
    threads = []
    for entry in lists["threads"]:
        if not isinstance(entry, dict):
            fatal.append("thread entry must be an object")
            continue
        threads.append(entry)
        tid = entry.get("id")
        if not tid:
            fatal.append("thread missing id")
        if not entry.get("first_seen"):
            fatal.append(f"thread {tid} missing first_seen")
        tstatus = entry.get("status")
        if tstatus not in THREAD_STATUSES:
            fatal.append(f"thread {tid} invalid status: {tstatus!r}")
        if tstatus == "paid" and not entry.get("payoff_chapter"):
            fatal.append(f"thread {tid} paid without payoff_chapter")
        if tstatus == "open" and entry.get("payoff_chapter"):
            fatal.append(f"thread {tid} is open but has payoff_chapter")
        if tstatus == "abandoned" and entry.get("payoff_chapter"):
            warn.append(f"thread {tid} abandoned but has payoff_chapter")
        if status == "canon" and tstatus == "branch":
            fatal.append(f"branch thread {tid} pollutes canon state")
        first = chapter_number(entry.get("first_seen"))
        payoff = chapter_number(entry.get("payoff_chapter"))
        planned = chapter_number(entry.get("payoff_planned"))
        if first is not None and payoff is not None and payoff < first:
            fatal.append(f"thread {tid} payoff_chapter before first_seen")
        if first is not None and planned is not None and planned < first:
            warn.append(f"thread {tid} payoff_planned before first_seen")
        related = entry.get("related_characters", [])
        if not isinstance(related, list):
            fatal.append(f"thread {tid} related_characters must be a list")
        elif known_names:
            for name in related:
                if name not in known_names:
                    warn.append(f"thread {tid} related character not in characters: {name}")
    thread_ids = [t["id"] for t in threads if t.get("id")]
    for tid, count in Counter(thread_ids).items():
        if count > 1:
            fatal.append(f"duplicate thread id: {tid}")

    # open_threads is a derived index; it must agree with threads exactly.
    if "open_threads" in data:
        listed = lists["open_threads"]
        if any(not isinstance(x, str) for x in listed):
            fatal.append("open_threads must contain thread id strings")
        listed_set = {x for x in listed if isinstance(x, str)}
        if len(listed_set) != len(listed):
            fatal.append("open_threads contains duplicates")
        actual_open = {t["id"] for t in threads
                       if t.get("status") == "open" and t.get("id")}
        for tid in sorted(listed_set - set(thread_ids)):
            fatal.append(f"open_threads lists unknown thread: {tid}")
        for tid in sorted(listed_set - actual_open):
            if tid in thread_ids:
                fatal.append(f"open_threads lists thread that is not open: {tid}")
        for tid in sorted(actual_open - listed_set):
            fatal.append(f"open thread missing from open_threads: {tid}")

    # --- author decisions -------------------------------------------------
    decisions = []
    for entry in lists["author_decisions_needed"]:
        if not isinstance(entry, dict):
            fatal.append("author decision entry must be an object")
            continue
        decisions.append(entry)
        did = entry.get("id")
        if not did:
            fatal.append("author decision missing id")
        if not entry.get("question"):
            fatal.append(f"decision {did} missing question")
        fallback = entry.get("if_undecided")
        if fallback is None:
            warn.append(f"decision {did} has no if_undecided; treat as pause")
        elif fallback not in DECISION_FALLBACKS:
            fatal.append(f"decision {did} invalid if_undecided: {fallback!r}")
        if entry.get("red_line") and fallback != "pause":
            fatal.append(f"red-line decision {did} must pause")
        if fallback == "use_default" and not entry.get("default_option"):
            fatal.append(f"decision {did} use_default without default_option")
        options = entry.get("options")
        if isinstance(options, list) and len(options) < 2:
            warn.append(f"decision {did} has fewer than two options")
    decision_ids = [d["id"] for d in decisions if d.get("id")]
    for did, count in Counter(decision_ids).items():
        if count > 1:
            fatal.append(f"duplicate decision id: {did}")
    if status == "canon" and decisions:
        warn.append("canon state still carries unresolved author decisions")

    # --- actions -----------------------------------------------------------
    for entry in lists["actions"]:
        if not isinstance(entry, dict):
            fatal.append("action entry must be an object")
            continue
        actor = entry.get("character")
        if not actor:
            fatal.append("action missing character")
            continue
        if known_names and actor not in known_names:
            warn.append(f"action by unknown character: {actor}")
        mode = entry.get("mode")
        if mode is not None and mode not in NON_PRESENT_MODES + ("present",):
            warn.append(f"action by {actor} has unknown mode: {mode!r}")
        non_present = bool(entry.get("flashback")) or mode in NON_PRESENT_MODES
        if actor in dead and not non_present:
            fatal.append(f"dead character acts: {actor}")

    # --- timeline ------------------------------------------------------------
    event_ids = []
    for entry in lists["timeline"]:
        if not isinstance(entry, dict):
            fatal.append("timeline entry must be an object")
            continue
        eid = entry.get("event_id")
        if not eid:
            fatal.append("timeline event missing event_id")
        else:
            event_ids.append(eid)
        estatus = entry.get("status")
        if estatus is not None and estatus not in STATUSES:
            fatal.append(f"timeline event {eid} invalid status: {estatus!r}")
        if status == "canon" and estatus in ("candidate", "branch"):
            fatal.append(f"{estatus} timeline event {eid} pollutes canon state")
        if not entry.get("story_time"):
            warn.append(f"timeline event {eid} missing story_time (write unknown, do not guess)")
    for eid, count in Counter(event_ids).items():
        if count > 1:
            fatal.append(f"duplicate timeline event id: {eid}")

    # --- timeline travel: same character, two places, not enough time ---
    # Events may carry numeric story_minutes (minutes since story epoch)
    # and duration_minutes; travel table: data["travel_minutes"] as
    # {"A|B": minutes} (symmetric). Unknown times are never guessed.
    travel = data.get("travel_minutes", {})
    if not isinstance(travel, dict):
        fatal.append("travel_minutes must be an object")
        travel = {}
    def travel_needed(a, b):
        if a == b:
            return 0
        for key in (f"{a}|{b}", f"{b}|{a}"):
            v = travel.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return v
        return None
    by_char = {}
    for entry in lists["timeline"]:
        if not isinstance(entry, dict):
            continue
        start = entry.get("story_minutes")
        if start is None:
            continue
        if isinstance(start, bool) or not isinstance(start, (int, float)):
            fatal.append(f"timeline event {entry.get('event_id')} story_minutes must be a number")
            continue
        dur = entry.get("duration_minutes", 0)
        if isinstance(dur, bool) or not isinstance(dur, (int, float)) or dur < 0:
            fatal.append(f"timeline event {entry.get('event_id')} duration_minutes must be a non-negative number")
            dur = 0
        chars = entry.get("characters", [])
        if not isinstance(chars, list):
            fatal.append(f"timeline event {entry.get('event_id')} characters must be a list")
            continue
        for name in chars:
            by_char.setdefault(name, []).append(
                (start, start + dur, entry.get("location"), entry.get("event_id")))
    for name, events in by_char.items():
        events.sort()
        for (s1, e1, loc1, id1), (s2, e2, loc2, id2) in zip(events, events[1:]):
            if loc1 and loc2 and loc1 != loc2 and s2 < e1:
                fatal.append(f"{name} in two places at once: {id1} ({loc1}) overlaps {id2} ({loc2})")
                continue
            if loc1 and loc2 and loc1 != loc2:
                need = travel_needed(loc1, loc2)
                gap = s2 - e1
                if need is None:
                    warn.append(f"no travel time known {loc1}->{loc2} for {name} ({id1}->{id2}); gap {gap:g} min unverified")
                elif gap < need:
                    fatal.append(f"{name} cannot travel {loc1}->{loc2} in {gap:g} min (needs {need:g}): {id1}->{id2}")

    # --- misc lists ------------------------------------------------------------
    for entry in lists["forbidden_changes"]:
        if isinstance(entry, str) and not entry.strip():
            warn.append("empty forbidden_changes entry")
        elif isinstance(entry, dict) and not (entry.get("id") or entry.get("rule")):
            warn.append("forbidden_changes entry without id or rule")
    secrets = [s for s in lists["revealed_secrets"] if isinstance(s, str)]
    for secret, count in Counter(secrets).items():
        if count > 1:
            warn.append(f"secret revealed more than once: {secret}")

    # --- quality metrics ---------------------------------------------------------
    metrics = data.get("quality_metrics", {})
    if not isinstance(metrics, dict):
        fatal.append("quality_metrics must be an object")
    else:
        for key in ("setting_conflicts", "motivation_breaks"):
            value = metrics.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                fatal.append(f"quality_metrics.{key} must be a number")
            elif value < 0:
                fatal.append(f"quality_metrics.{key} must not be negative")
            elif value > 0:
                warn.append(f"{key} > 0: resolve before canon")
        for key in ("situation_changed", "new_question"):
            if key in metrics and not isinstance(metrics[key], bool):
                warn.append(f"quality_metrics.{key} should be true or false")

    return fatal, warn


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    args = [a for a in argv if a != "--strict"]
    strict = "--strict" in argv
    if len(args) != 1:
        print("usage: validate_state.py state.json [--strict]")
        return 2
    try:
        with open(args[0], encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:  # unreadable file or invalid JSON
        print(f"FATAL unreadable JSON: {exc}")
        return 2
    fatal, warn = validate(data)
    for message in fatal:
        print("FATAL", message)
    for message in warn:
        print("WARN", message)
    print(f"result: {len(fatal)} fatal, {len(warn)} warning")
    if fatal or (strict and warn):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
