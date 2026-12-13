#!/usr/bin/env python3
"""Zero-dependency tests: python3 -m unittest discover -s tests -v"""
import copy
import importlib.util
import json
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "validate_state", ROOT / "scripts" / "validate_state.py")
validator = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(validator)
validate = validator.validate

EXAMPLE = json.loads(
    (ROOT / "examples" / "state.example.json").read_text(encoding="utf-8"))


def fresh():
    return copy.deepcopy(EXAMPLE)


class TestValidator(unittest.TestCase):
    def test_example_passes_clean(self):
        self.assertEqual(validate(fresh()), ([], []))

    def test_malformed_types_report_not_crash(self):
        state = fresh()
        state["characters"] = "主角"
        state["quality_metrics"] = {"setting_conflicts": "很多"}
        fatal, _ = validate(state)
        self.assertTrue(any("characters must be a list" in f for f in fatal))
        self.assertTrue(any("setting_conflicts must be a number" in f for f in fatal))

    def test_canon_requires_author_confirmation(self):
        state = fresh()
        state["status"] = "canon"
        fatal, _ = validate(state)
        self.assertTrue(any("confirmed_by_author" in f for f in fatal))

    def test_open_threads_must_agree_with_threads(self):
        state = fresh()
        state["open_threads"] = ["T999"]
        fatal, _ = validate(state)
        self.assertTrue(any("unknown thread: T999" in f for f in fatal))
        self.assertTrue(any("missing from open_threads: T001" in f for f in fatal))

    def test_thread_payoff_before_first_seen(self):
        state = fresh()
        state["threads"][0].update(
            first_seen="C010", status="paid", payoff_chapter="C003")
        state["open_threads"] = []
        fatal, _ = validate(state)
        self.assertTrue(any("before first_seen" in f for f in fatal))

    def test_open_thread_with_payoff_chapter(self):
        state = fresh()
        state["threads"][0]["payoff_chapter"] = "C012"
        fatal, _ = validate(state)
        self.assertTrue(any("open but has payoff_chapter" in f for f in fatal))

    def test_dead_character_modes(self):
        state = fresh()
        state["characters"].append({"name": "師父", "alive": False})
        state["actions"] = [{"character": "師父"}]
        fatal, _ = validate(state)
        self.assertTrue(any("dead character acts" in f for f in fatal))
        for mode in ("flashback", "dream", "memory", "recording", "message"):
            state["actions"] = [{"character": "師父", "mode": mode}]
            fatal, _ = validate(state)
            self.assertFalse(any("dead character acts" in f for f in fatal), mode)

    def test_candidate_fact_pollutes_canon(self):
        state = fresh()
        state.update(status="canon", confirmed_by_author=True)
        state["world_facts"] = [{"id": "F001", "status": "candidate"}]
        fatal, _ = validate(state)
        self.assertTrue(any("pollutes canon" in f for f in fatal))

    def test_red_line_decision_must_pause_and_default_needs_option(self):
        state = fresh()
        state["author_decisions_needed"] = [
            {"id": "D001", "question": "是否刪除人格？",
             "red_line": True, "if_undecided": "keep_ambiguous"},
            {"id": "D002", "question": "用哪個結局？",
             "if_undecided": "use_default"},
        ]
        fatal, _ = validate(state)
        self.assertTrue(any("red-line decision D001 must pause" in f for f in fatal))
        self.assertTrue(any("use_default without default_option" in f for f in fatal))

    def test_duplicate_ids(self):
        state = fresh()
        state["threads"].append(copy.deepcopy(state["threads"][0]))
        state["timeline"] = [
            {"event_id": "E001", "story_time": "unknown"},
            {"event_id": "E001", "story_time": "unknown"},
        ]
        fatal, _ = validate(state)
        self.assertTrue(any("duplicate thread id" in f for f in fatal))
        self.assertTrue(any("duplicate timeline event id" in f for f in fatal))

    def test_top_level_must_be_object(self):
        fatal, _ = validate(["not", "a", "state"])
        self.assertEqual(fatal, ["top level must be an object"])


if __name__ == "__main__":
    unittest.main()

class TestTravelAndChapter(unittest.TestCase):
    def base(self, **kw):
        d={"chapter_id":"C002","version":"v1","status":"draft"}
        d.update(kw); return d
    def test_impossible_travel(self):
        d=self.base(travel_minutes={"彰化|台北":120},timeline=[
            {"event_id":"E1","story_time":"d1","story_minutes":480,"duration_minutes":30,"location":"彰化","characters":["主角"]},
            {"event_id":"E2","story_time":"d1","story_minutes":540,"location":"台北","characters":["主角"]}])
        fatal,_=validate(d); self.assertTrue(any("cannot travel" in f for f in fatal))
    def test_two_places_at_once(self):
        d=self.base(timeline=[
            {"event_id":"E1","story_time":"d1","story_minutes":480,"duration_minutes":60,"location":"彰化","characters":["主角"]},
            {"event_id":"E2","story_time":"d1","story_minutes":500,"location":"台北","characters":["主角"]}])
        fatal,_=validate(d); self.assertTrue(any("two places" in f for f in fatal))
    def test_unknown_travel_warns_not_fatal(self):
        d=self.base(timeline=[
            {"event_id":"E1","story_time":"d1","story_minutes":480,"location":"彰化","characters":["主角"]},
            {"event_id":"E2","story_time":"d1","story_minutes":900,"location":"台北","characters":["主角"]}])
        fatal,warn=validate(d); self.assertEqual(fatal,[]); self.assertTrue(warn)
    def test_chapter_counts(self):
        sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
        import check_chapter
        r=check_chapter.analyze("「走吧。」他說。\n\n夜色落下。")
        self.assertEqual(r["cjk_chars"],8); self.assertEqual(r["dialogue_cjk_chars"],2)
