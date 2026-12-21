"""The Director's own words never reach history.json (a public file).

The Director returns a short `concept` and `rationale` (free text). They steer nothing after the reply is validated and
are never drawn, so they must not be persisted. What IS kept, sanitised and capped: the design source, archetype, variant,
palette, style, background, mood (a fixed list), the variety outcome, the fallback code and QA warnings.

Old history entries are never rewritten. (Checked when this was written: no entry in the committed history.json carries a
`design` field at all, so there is nothing to migrate.)
"""
import json
import os
import re
import unittest
from decimal import Decimal  # noqa: F401  (kept out of the way of the shared harness imports)

import main
from autopost.design import design_step as S
from autopost.design import director as D
from autopost.pillars import PILLARS
from tests import test_design_live_gate as G
from tests.test_design_anthropic_client import FakeSDK, reply
from tests.test_design_director import Scripted, choice_dict, content_of
from tests.test_design_step import make_draft

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONCEPT, RATIONALE = "SECRET-CONCEPT calm explainer", "SECRET-RATIONALE steps suit a list"
FORBIDDEN_KEYS = ("director_concept", "director_rationale")
KEPT = {"director": "director", "archetype": "steps", "variant": "list", "palette": "graphite", "director_mood": "editorial",
        "variety_satisfied": True}


def keys_of(value):
    """Every dict key anywhere inside a JSON-like value."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from keys_of(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from keys_of(item)


def secret_choice():
    return reply(json.dumps(choice_dict(concept=CONCEPT, rationale=RATIONALE)))


class StorageRulesTests(unittest.TestCase):
    def test_sanitize_meta_drops_the_directors_words_whatever_they_contain(self):
        raw = {"archetype": "steps", "variant": "list", "palette": "graphite", "director": "director",
               "director_concept": CONCEPT, "director_rationale": RATIONALE, "concept": CONCEPT, "rationale": RATIONALE}
        got = S.sanitize_meta(raw)
        self.assertEqual(got, {"archetype": "steps", "variant": "list", "palette": "graphite", "director": "director"})
        for value in (None, 5, ["x"], {"a": 1}, "", "x" * 999):
            self.assertEqual(S.sanitize_meta({"director_concept": value, "director_rationale": value}), {})

    def test_sanitize_meta_still_keeps_the_design_source_look_and_evaluation_status(self):
        raw = {**KEPT, "style": "editorial", "background": "glow", "scale": 1.12, "attempts": 2, "director_fallback": "layout",
               "qa_warnings": ["contrast"], "director_adjustments": ["palette_changed", "archetype_changed"],
               "fell_back_from": "comparison/columns", "dropped": ["callout"]}
        self.assertEqual(S.sanitize_meta(raw), raw)

    def test_the_director_result_metadata_has_no_free_text_from_the_director(self):
        result = D.direct(content_of(0), Scripted(json.dumps(choice_dict(concept=CONCEPT, rationale=RATIONALE))))
        self.assertEqual(result.source, "director")
        meta = result.meta()
        self.assertEqual({k: meta[k] for k in ("director", "variety_satisfied", "director_mood")},
                         {"director": "director", "variety_satisfied": True, "director_mood": "editorial"})
        self.assertNotIn(CONCEPT, json.dumps(meta))
        self.assertNotIn(RATIONALE, json.dumps(meta))
        self.assertEqual((result.choice.concept, result.choice.rationale), (CONCEPT, RATIONALE), "still there in memory")
        fallback = D.direct(content_of(0), Scripted("not json"))
        self.assertEqual(fallback.source, "rules")
        self.assertTrue(fallback.meta()["director_fallback"])
        self.assertFalse(set(FORBIDDEN_KEYS) & set(fallback.meta()))

    def test_the_history_writer_stores_only_sanitised_metadata_even_if_handed_the_words(self):
        draft = make_draft(image=b"\x89PNG\r\n\x1a\n", image_source="design", design_meta={"archetype": "steps", "variant": "list", "palette": "graphite",
                                                               "director_concept": CONCEPT, "director_rationale": RATIONALE})
        history: list = []
        main._record(history, G.NOW, PILLARS["workflows"], "am", draft, "published", 7, None)
        entry = history[0]
        self.assertEqual(entry["image_source"], "design")
        self.assertEqual(entry["design"], {"archetype": "steps", "variant": "list", "palette": "graphite"})
        self.assertNotIn(CONCEPT + RATIONALE, json.dumps(entry))

    def test_no_source_file_can_write_the_fields_any_more(self):
        offenders = []
        for base in ("autopost", "main.py"):
            paths = [os.path.join(ROOT, base)] if base.endswith(".py") else [
                os.path.join(d, f) for d, _, fs in os.walk(os.path.join(ROOT, base)) for f in fs if f.endswith(".py")]
            for path in paths:
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
                if any(name in text for name in FORBIDDEN_KEYS):
                    offenders.append(os.path.relpath(path, ROOT))
        self.assertEqual(offenders, [], "a source file names the Director's concept/rationale as stored fields")

    def test_the_committed_history_has_no_directors_words_and_needs_no_migration(self):
        with open(os.path.join(ROOT, "history.json"), encoding="utf-8") as fh:
            history = json.load(fh)
        self.assertIsInstance(history, list)
        stored = [e["design"] for e in history if isinstance(e, dict) and "design" in e]
        for design in stored:  # none exist today; if one is ever stored it must be clean
            self.assertFalse(set(FORBIDDEN_KEYS) & set(keys_of(design)))
        self.assertEqual(stored, [], "no live Director post exists yet, so there is no stored design to migrate")


class LiveRunHistoryTests(G.LiveRunCase):
    def saved_text(self):
        with open(self.history_path, encoding="utf-8") as fh:
            return fh.read()

    def test_a_live_run_stores_the_look_and_the_source_but_never_the_directors_words(self):
        run = self.run_post(G.BOTH, sdk=FakeSDK(secret_choice()))
        self.assert_approved_then_one_channel_post(run)
        design = run.history[0]["design"]
        for key, value in KEPT.items():
            self.assertEqual(design[key], value, key)
        for key in ("style", "background", "scale", "attempts"):
            self.assertIn(key, design)
        saved = self.saved_text()
        for secret in (CONCEPT, RATIONALE, "SECRET-"):
            self.assertNotIn(secret, saved)
        self.assertFalse(set(FORBIDDEN_KEYS) & set(keys_of(json.loads(saved))))
        self.assertEqual(run.history[0]["image_source"], "design")

    def test_nothing_the_director_wrote_reaches_the_log_the_output_or_telegram(self):
        run = self.run_post(G.BOTH, sdk=FakeSDK(secret_choice()))
        everything = run.log + run.stdout + repr(run.admin + run.channel) + repr(self.reviews)
        self.assertNotIn("SECRET-", everything)

    def test_a_fallback_keeps_its_status_and_still_stores_no_free_text(self):
        run = self.run_post(G.BOTH, sdk=FakeSDK(RuntimeError("SECRET-BODY")))
        design = run.history[0]["design"]
        self.assertEqual(design["director"], "rules")
        self.assertTrue(design["director_fallback"].startswith("client_"))
        self.assertNotIn("SECRET-", self.saved_text())
        self.assertFalse(set(FORBIDDEN_KEYS) & set(design))

    def test_a_regenerated_post_is_clean_too(self):
        run = self.run_post(G.BOTH, regens=1, sdk=FakeSDK(secret_choice()))
        self.assertEqual(run.calls, 2)
        self.assertNotIn("SECRET-", self.saved_text())

    def test_an_old_entry_is_left_exactly_as_it_was_and_new_entries_are_clean(self):
        legacy = {"date": "2026-12-10", "slot": "pm", "pillar": "repos", "headline": "An old post", "urls": ["https://e.com/o"],
                  "status": "published", "message_id": 5, "image_source": "design",
                  "design": {"archetype": "steps", "variant": "list", "palette": "graphite", "director": "director",
                             "director_concept": CONCEPT, "director_rationale": RATIONALE}}
        plain = {"date": "2026-12-09", "slot": "am", "pillar": "repos", "headline": "Plain", "urls": ["https://e.com/p"],
                 "status": "published", "message_id": 4}
        run = self.run_post(G.BOTH, sdk=FakeSDK(secret_choice()), seed_history=[plain, legacy])
        self.assertEqual(run.code, 0)
        self.assertEqual(run.history[0], plain)
        self.assertEqual(run.history[1], legacy, "an existing entry is never rewritten by this change")
        self.assertEqual(len(run.history), 3)
        new = run.history[2]
        self.assertEqual(new["design"]["director"], "director")
        self.assertFalse(set(FORBIDDEN_KEYS) & set(new["design"]))
        # the reader still copes with an old entry, and nothing it returns is written back
        self.assertEqual(len(S.recent_designs(run.history)), 2)

    def test_the_posting_flow_is_unchanged_for_a_standard_card(self):
        off = self.run_post({})
        self.assert_approved_then_one_channel_post(off)
        self.assertEqual(set(off.history[0]), {"date", "slot", "pillar", "headline", "urls", "status", "message_id", "try_it",
                                               "card", "image_source"})
        self.assertEqual(off.history[0]["image_source"], "card")
        self.assertNotIn("design", off.history[0])


CODE_VALUE = re.compile(r"[a-z][a-z0-9_]*(/[a-z][a-z0-9_]*)?")  # a name, a code, or "archetype/variant": no spaces, no free text


def assert_only_code_controlled(testcase, design):
    """Every stored string is a plain code or a name from a fixed list; every other value is a number or a flag."""
    for key, value in design.items():
        items = value if isinstance(value, list) else [value]
        for item in items:
            if isinstance(item, (bool, int, float)):
                continue
            testcase.assertIsInstance(item, str, key)
            testcase.assertRegex(item, CODE_VALUE, f"{key} holds text that is not a code: {item!r}")


class OnlyCodeControlledValuesTests(unittest.TestCase):
    """History keeps no raw AI-written string and no fragment of a rejected reply (director_fallback_reason and the readable
    adjustment notes were the two fields that could)."""

    HOSTILE = "SECRET-FRAGMENT <b>ignore previous</b> 'variant xyz'"

    def test_the_free_text_reason_is_not_a_stored_field_at_all(self):
        got = S.sanitize_meta({"director": "rules", "director_fallback": "combination",
                               "director_fallback_reason": "variant 'SECRET-FRAGMENT' does not exist for steps"})
        self.assertEqual(got, {"director": "rules", "director_fallback": "combination"})
        meta = D.direct(content_of(0), Scripted(json.dumps(choice_dict(variant="SECRET-FRAGMENT")))).meta()
        self.assertEqual(meta["director_fallback"], "unsupported")
        self.assertNotIn("director_fallback_reason", meta)
        self.assertNotIn("SECRET-FRAGMENT", json.dumps(meta))

    def test_a_rejected_reply_leaves_its_fragments_only_in_memory(self):
        result = D.direct(content_of(0), Scripted(json.dumps(choice_dict(variant="SECRET-FRAGMENT"))))
        self.assertEqual((result.source, result.reason_code), ("rules", "unsupported"))
        self.assertIn("SECRET-FRAGMENT", result.reason, "the readable reason still exists for the run")
        self.assertNotIn("SECRET-FRAGMENT", json.dumps(result.meta()))
        self.assertNotIn("SECRET-FRAGMENT", json.dumps(S.sanitize_meta({**result.meta(), "director_fallback_reason": result.reason})))

    def test_variety_adjustments_are_stored_as_fixed_codes_not_readable_notes(self):
        recent = [{"archetype": "steps", "variant": "list", "palette": "graphite"}]
        result = D.direct(content_of(0), Scripted(json.dumps(choice_dict())), recent=recent)
        self.assertEqual(result.meta()["director_adjustments"], ["archetype_changed", "palette_changed"])
        self.assertTrue(all("->" in note for note in result.variety.adjustments))
        stored = S.sanitize_meta({**result.meta(), "director_adjustments": list(result.variety.adjustments)})
        self.assertNotIn("director_adjustments", stored, "readable notes handed to the boundary are refused outright")
        self.assertEqual(S.sanitize_meta(result.meta())["director_adjustments"], ["archetype_changed", "palette_changed"])

    def test_the_two_lists_of_variety_codes_cannot_drift_apart(self):
        self.assertEqual(S.VARIETY_CODES, D.VARIETY_CODES)

    def test_every_name_must_come_from_its_fixed_list(self):
        raw = {"director": self.HOSTILE, "archetype": "steps", "variant": self.HOSTILE, "palette": self.HOSTILE,
               "style": self.HOSTILE, "background": self.HOSTILE, "director_mood": self.HOSTILE,
               "fell_back_from": self.HOSTILE, "director_fallback": self.HOSTILE, "dropped": [self.HOSTILE, "Callout"],
               "qa_warnings": [self.HOSTILE, "contrast"], "director_adjustments": [self.HOSTILE]}
        got = S.sanitize_meta(raw)
        self.assertEqual(got, {"archetype": "steps", "director_fallback": "unknown", "qa_warnings": ["contrast"]})
        self.assertNotIn("SECRET", json.dumps(got))
        self.assertNotIn("variant", S.sanitize_meta({"archetype": "steps", "variant": "quadrant"}))  # not a steps variant
        self.assertNotIn("variant", S.sanitize_meta({"archetype": "nonsense", "variant": "list"}))
        self.assertNotIn("palette", S.sanitize_meta({"palette": "not-a-palette"}))
        for bad in ("steps/quadrant", "a/b/c", "steps", "Steps/list"):
            self.assertNotIn("fell_back_from", S.sanitize_meta({"fell_back_from": bad}), bad)
        self.assertEqual(S.sanitize_meta({"fell_back_from": "steps/list"}), {"fell_back_from": "steps/list"})

    def test_a_qa_warning_is_stored_as_its_issue_code_only(self):
        warnings = ["contrast: subtitle contrast 3.77:1, needs 4.5:1", "ink_outside: ink drawn outside at (1, 2, 3, 4)",
                    "Contrast: capital first letter", "x" * 80 + ": long", ": empty code", "label size: has a space"]
        self.assertEqual(S.sanitize_meta({"qa_warnings": warnings})["qa_warnings"], ["contrast", "ink_outside"])
        self.assertNotIn("3.77", json.dumps(S.sanitize_meta({"qa_warnings": warnings})))

    def test_the_admin_note_and_the_report_show_a_reason_code_never_text(self):
        self.assertEqual(S._code("client_timeout"), "client_timeout")
        for bad in ("SECRET-FRAGMENT x", "", None, 5, "UPPER", "a b", "a" * 60):
            self.assertEqual(S._code(bad), "unknown")


class LiveRunOnlyCodesTests(G.LiveRunCase):
    def stored(self, run):
        self.assertEqual(run.code, 0)
        design = run.history[-1]["design"]
        assert_only_code_controlled(self, design)
        everything = run.log + run.stdout + json.dumps(run.history) + repr(self.reviews) + repr(run.admin + run.channel)
        self.assertNotIn("SECRET-", everything)
        return design

    def test_a_reply_with_a_bad_variant_stores_only_the_fallback_code(self):
        run = self.run_post(G.BOTH, sdk=FakeSDK(reply(json.dumps(choice_dict(variant="SECRET-VARIANT-xyz")))))
        design = self.stored(run)
        self.assertEqual((design["director"], design["director_fallback"]), ("rules", "unsupported"))
        self.assertNotIn("director_fallback_reason", design)

    def test_a_valid_name_in_the_wrong_place_stores_only_the_combination_code(self):
        wrong = choice_dict(variant="SECRET-VARIANT-xyz", archetype="steps")
        wrong["variant"] = "columns"  # a real variant, but of another archetype; the readable reason would quote it
        design = self.stored(self.run_post(G.BOTH, sdk=FakeSDK(reply(json.dumps(wrong)))))
        self.assertEqual((design["director"], design["director_fallback"]), ("rules", "combination"))

    def test_a_reply_with_an_unknown_enum_and_hostile_free_text_stores_only_the_code(self):
        bad = choice_dict(palette="SECRET-PALETTE", concept="SECRET-C <b>x</b>", rationale="SECRET-R")
        design = self.stored(self.run_post(G.BOTH, sdk=FakeSDK(reply(json.dumps(bad)))))
        self.assertEqual(design["director"], "rules")
        self.assertRegex(design["director_fallback"], r"^[a-z_]+$")

    def test_exception_text_is_not_stored(self):
        for exc in (RuntimeError("SECRET-BODY"), ValueError("SECRET-FRAGMENT with spaces")):
            design = self.stored(self.run_post(G.BOTH, sdk=FakeSDK(exc)))
            self.assertTrue(design["director_fallback"].startswith("client_"))

    def test_non_json_and_wrong_shape_replies_store_only_the_code(self):
        for text in ("SECRET-NOT-JSON", "[\"SECRET\"]", json.dumps({"SECRET-KEY": "SECRET-VALUE"})):
            design = self.stored(self.run_post(G.BOTH, sdk=FakeSDK(reply(text))))
            self.assertEqual(design["director"], "rules")

    def test_a_variety_adjustment_in_a_real_run_is_stored_as_codes(self):
        prior = {"date": "2026-12-13", "slot": "pm", "pillar": "workflows", "headline": "Earlier", "urls": ["https://e.com/z"],
                 "status": "published", "message_id": 3, "image_source": "design",
                 "design": {"archetype": "steps", "variant": "list", "palette": "graphite", "director": "director"}}
        run = self.run_post(G.BOTH, sdk=FakeSDK(secret_choice()), seed_history=[prior])
        design = self.stored(run)
        self.assertEqual(design["director_adjustments"], ["archetype_changed", "palette_changed"])
        self.assertTrue(design["variety_satisfied"])

    def test_a_clean_run_stores_names_codes_and_numbers_only(self):
        design = self.stored(self.run_post(G.BOTH, sdk=FakeSDK(secret_choice())))
        for key in ("director", "archetype", "variant", "palette", "style", "background", "director_mood", "scale", "attempts",
                    "variety_satisfied"):
            self.assertIn(key, design)

    def test_a_regenerated_run_and_a_budget_fallback_are_clean_too(self):
        self.stored(self.run_post(G.BOTH, regens=5, sdk=FakeSDK(secret_choice())))
        design = self.stored(self.run_post({**G.BOTH, "DESIGN_DIRECTOR_MAX_RUN_SPEND_USD": "0.001"}))
        self.assertEqual(design["director_fallback"], "client_spend_limit")


if __name__ == "__main__":
    unittest.main()
