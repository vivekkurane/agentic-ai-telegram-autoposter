"""The offline Creative Director (P1.3-1b-1): parsing, validation, expansion, variety, fallback, the client boundary,
and proof that nothing here reaches the network, changes the post's words, or is used by the pipeline. Every client in
this file is a fake."""
import ast
import json
import os
import random
import socket
import unittest
from dataclasses import replace
from unittest import mock

from autopost import brand as B
from autopost.card import BODY_MAX, HEAD_MAX, SUBTITLE_MAX, TITLE_MAX, CardSpec, Point
from autopost.design import director as D
from autopost.design.engine import render, render_any
from autopost.design.fallback import compatible, pick_spec
from autopost.design.palettes import DARK_IDS, LIGHT_IDS, PALETTES
from autopost.design.profiles import TG_CARD
from autopost.design.samples import SYNTHETIC
from autopost.design.spec import IMPLEMENTED, RECIPES, Content, SpecError, parse_spec, schema_issues
from autopost.design.svgout import to_svg
from autopost.design.telegram import design_card

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HANDLE = B.TELEGRAM_HANDLE


def content_of(i: int, **over) -> Content:
    s = SYNTHETIC[i]
    c = Content.from_card(s["card"], tag=s["tag"], pillar_key=s["pillar"], handle=HANDLE, try_it=s["try_it"])
    return replace(c, **over) if over else c


def make_content(n: int, *, title="A post about agents", code=(), flow=(), points=3, try_it="") -> Content:
    card = CardSpec(title=f"{title} {n}", subtitle="What the reader learns here",
                    points=tuple(Point(f"Head {i}", f"Body text number {i} for post {n}.") for i in range(points)),
                    code=tuple(code), flow=tuple(flow))
    return Content.from_card(card, tag="Agent workflow", pillar_key="workflows", handle=HANDLE, try_it=try_it)


def choice_dict(**over) -> dict:
    base = {"archetype": "steps", "variant": "list", "palette": "graphite", "mood": "editorial", "background": "glow",
            "intensity": "low", "scale": "balanced", "title_weight": 700, "emphasis": "marker", "icons": "badge",
            "flow_strip": "auto", "try_it": "auto", "concept": "A calm explainer", "rationale": "Steps suit a list."}
    base.update(over)
    return base


def read(*parts) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class Scripted:
    """A fake Director client: returns what it is given (or raises it), and counts the calls."""

    def __init__(self, reply):
        self.reply, self.calls, self.requests = reply, 0, []

    def decide(self, request):
        self.calls += 1
        self.requests.append(request)
        if isinstance(self.reply, BaseException):
            raise self.reply
        reply = self.reply(request) if callable(self.reply) else self.reply
        return reply


def code_of(result) -> str:
    return result.reason_code


class ParsingTests(unittest.TestCase):
    def test_a_valid_choice_parses_from_a_dict_and_from_json_text(self):
        c = content_of(0)
        for raw in (choice_dict(), json.dumps(choice_dict())):
            choice = D.validate_choice(D.parse_response(raw), c)
            self.assertEqual((choice.archetype, choice.variant, choice.palette), ("steps", "list", "graphite"))
            self.assertEqual(choice.title_weight, 700)
            self.assertEqual(choice.rationale, "Steps suit a list.")
        self.assertEqual(D.validate_choice(choice_dict(), c).as_dict().keys(), choice_dict().keys())

    def test_empty_and_malformed_responses(self):
        for raw, code in ((None, "empty"), ("", "empty"), ("  \n", "empty"), (b"", "empty"), ("not json", "not_json"),
                          ("{", "not_json"), ("[1, 2]", "not_object"), ("42", "not_object"), ("null", "not_object"),
                          (b'{"a": 1}', "malformed"), (42, "malformed"), (["x"], "malformed")):
            with self.assertRaises(D.DirectorError, msg=repr(raw)) as ctx:
                D.parse_response(raw)
            self.assertEqual(ctx.exception.code, code, repr(raw))

    def test_missing_fields(self):
        c = content_of(0)
        for key in choice_dict():
            data = choice_dict()
            del data[key]
            with self.assertRaises(D.DirectorError, msg=key) as ctx:
                D.validate_choice(data, c)
            self.assertEqual(ctx.exception.code, "missing_fields", key)
            self.assertIn(key, " ".join(ctx.exception.issues))
        with self.assertRaises(D.DirectorError) as ctx:
            D.validate_choice({}, c)
        self.assertEqual(ctx.exception.code, "missing_fields")

    def test_unknown_fields_and_wrong_types(self):
        c = content_of(0)
        for data in (choice_dict(font="Comic Sans"), choice_dict(svg="<svg/>"), choice_dict(title="A new title"),
                     choice_dict(concept=5), choice_dict(rationale=["a"]), "text"):
            with self.assertRaises(D.DirectorError) as ctx:
                D.validate_choice(data, c)
            self.assertEqual(ctx.exception.code, "schema", data)

    def test_unsupported_archetypes_palettes_and_options(self):
        c = content_of(0)
        for over in ({"archetype": "architecture"}, {"archetype": "cinematic"}, {"archetype": "made_up"},
                     {"palette": "neon"}, {"palette": "paper"}, {"background": "waves"}, {"scale": "huge"},
                     {"title_weight": 900}, {"title_weight": True}, {"emphasis": "blink"}, {"icons": "emoji"},
                     {"mood": "baroque"}, {"intensity": "high"}, {"flow_strip": "show"}, {"try_it": "rewrite"}):
            with self.assertRaises(D.DirectorError, msg=str(over)) as ctx:
                D.validate_choice(choice_dict(**over), c)
            self.assertEqual(ctx.exception.code, "unsupported", over)

    def test_light_palettes_only_when_allowed(self):
        c = content_of(0)
        for pid in LIGHT_IDS:
            with self.assertRaises(D.DirectorError):
                D.validate_choice(choice_dict(palette=pid), c)
            self.assertEqual(D.validate_choice(choice_dict(palette=pid), c, D.DirectorConfig(allow_light=True)).palette,
                             pid)

    def test_invalid_archetype_variant_combinations(self):
        for i, over in ((0, {"archetype": "steps", "variant": "row"}),
                        (0, {"archetype": "comparison", "variant": "quadrant", "mood": "editorial"}),  # 3 points
                        (1, {"archetype": "comparison", "variant": "columns"}),  # 4 points
                        (0, {"archetype": "code_spotlight", "variant": "top", "mood": "technical", "background": "grid"}),
                        (0, {"archetype": "workflow", "variant": "row", "mood": "technical", "background": "grid"}),
                        (0, {"archetype": "typographic", "variant": "list"})):
            with self.assertRaises(D.DirectorError, msg=str(over)) as ctx:
                D.validate_choice(choice_dict(**over), content_of(i))
            self.assertEqual(ctx.exception.code, "combination", over)

    def test_unsuitable_archetypes_are_rejected_unless_fit_is_not_required(self):
        # comparison for a post that is not a comparison; typographic for a post with code
        with self.assertRaises(D.DirectorError) as ctx:
            D.validate_choice(choice_dict(archetype="comparison", variant="columns"), content_of(3))
        self.assertEqual(ctx.exception.code, "unsuitable")
        stress = content_of(2)
        with self.assertRaises(D.DirectorError) as ctx:
            D.validate_choice(choice_dict(archetype="typographic", variant="editorial"), stress)
        self.assertEqual(ctx.exception.code, "unsuitable")
        loose = D.DirectorConfig(require_topic_fit=False)
        self.assertEqual(D.validate_choice(choice_dict(archetype="typographic", variant="editorial"), stress,
                                           loose).archetype, "typographic")

    def test_inconsistent_choices(self):
        c = content_of(0)
        for over in ({"mood": "minimal", "background": "grid"}, {"mood": "technical", "background": "solid"},
                     {"mood": "cinematic", "background": "dots"}, {"rationale": "   "}, {"rationale": "\n\t"}):
            with self.assertRaises(D.DirectorError, msg=str(over)) as ctx:
                D.validate_choice(choice_dict(**over), c)
            self.assertEqual(ctx.exception.code, "inconsistent", over)
        flowing = make_content(1, flow=("A", "B", "C"))
        with self.assertRaises(D.DirectorError) as ctx:
            D.validate_choice(choice_dict(archetype="workflow", variant="row", mood="technical", background="grid",
                                          flow_strip="hide"), flowing)
        self.assertEqual(ctx.exception.code, "inconsistent")

    def test_free_text_is_cleaned_and_cut(self):
        c = content_of(0)
        choice = D.validate_choice(choice_dict(concept="a​b\nc\x00d  e" + "x" * 300, rationale="why\r\n" + "y" * 400), c)
        self.assertEqual(len(choice.concept), 140)
        self.assertLessEqual(len(choice.rationale), 240)
        for text in (choice.concept, choice.rationale):
            self.assertTrue(text.isprintable(), repr(text))
        self.assertTrue(choice.concept.startswith("a b c d e"))


class ExpansionTests(unittest.TestCase):
    def test_every_valid_choice_expands_to_a_spec_the_engine_accepts(self):
        for i in range(4):
            c = content_of(i)
            for entry in D.allowed_designs(c):
                if entry["fit"] == "weak":
                    continue
                for variant in entry["variants"]:
                    mood = "technical" if entry["archetype"] in ("code_spotlight", "workflow") else "editorial"
                    choice = D.validate_choice(choice_dict(archetype=entry["archetype"], variant=variant, mood=mood,
                                                           background=D.BACKGROUNDS_BY_MOOD[mood][0]), c)
                    spec = D.expand(choice, c)
                    self.assertEqual(schema_issues(spec), [])
                    design = parse_spec(spec, c)
                    self.assertEqual((design.archetype, design.variant, design.palette),
                                     (choice.archetype, choice.variant, choice.palette))
                    self.assertEqual(spec["style"], choice.mood)

    def test_options_reach_the_spec(self):
        c = content_of(0)
        choice = D.validate_choice(choice_dict(scale="display", title_weight=600, emphasis="underline", icons="none",
                                               intensity="medium", background="dots", concept="Three paths"), c)
        design = parse_spec(D.expand(choice, c), c)
        self.assertEqual((design.scale, design.title_weight, design.emphasis, design.icons, design.intensity,
                          design.background, design.concept),
                         ("display", 600, "underline", "none", "medium", "dots", "Three paths"))

    def test_flow_strip_and_try_it_preferences(self):
        c = content_of(2)  # code, five flow labels, a Try it line
        comps = lambda **o: parse_spec(D.expand(D.validate_choice(choice_dict(**o), c), c), c).components
        self.assertIn("flow_row", comps())
        self.assertIn("callout", comps())
        self.assertNotIn("flow_row", comps(flow_strip="hide"))
        self.assertNotIn("callout", comps(try_it="omit"))
        self.assertIn("code_panel", comps())

    def test_the_spec_holds_no_post_text(self):
        c = content_of(2)
        spec = D.expand(D.validate_choice(choice_dict(), c), c)
        blob = json.dumps(spec)
        for text in (c.title, c.subtitle, c.try_it, *c.code, *c.flow, *(p.body for p in c.points)):
            self.assertNotIn(text, blob)


class CatalogueTests(unittest.TestCase):
    def test_topic_fit_follows_the_topic(self):
        code_flow = make_content(0, code=("pip install x",), flow=("Plan", "Act"))
        fit = D.topic_fit(code_flow)
        self.assertEqual((fit["code_spotlight"], fit["workflow"], fit["typographic"]), ("strong", "strong", "weak"))
        vs = make_content(1, title="RAG vs fine-tuning", points=3)
        self.assertEqual(D.topic_fit(vs)["comparison"], "strong")
        self.assertEqual(D.topic_fit(make_content(2, title="Plain topic", points=3))["comparison"], "weak")
        concept = make_content(3, title="Why agents fail", points=3)
        self.assertEqual(D.topic_fit(concept)["typographic"], "strong")
        steps = make_content(4, title="A step by step guide to evals", points=4)
        self.assertEqual(D.topic_fit(steps)["steps"], "strong")
        self.assertEqual(D.topic_fit(make_content(5, title="Plain topic", points=4))["steps"], "good")

    def test_allowed_designs_lists_strong_fits_first_and_only_drawable_pairs(self):
        for i in range(4):
            c = content_of(i)
            entries = D.allowed_designs(c)
            ranks = [D._FIT_RANK[e["fit"]] for e in entries]
            self.assertEqual(ranks, sorted(ranks))
            pairs = {(e["archetype"], v) for e in entries for v in e["variants"]}
            self.assertEqual(pairs, set(compatible(c)))

    def test_the_request_offers_no_unsuitable_design_and_no_light_palette(self):
        inp = D.build_input(content_of(3))
        self.assertNotIn("comparison", [e["archetype"] for e in inp.allowed])
        self.assertEqual(set(inp.palettes), set(DARK_IDS))
        light = D.build_input(content_of(3), config=D.DirectorConfig(allow_light=True))
        self.assertEqual(set(light.palettes), set(PALETTES))

    def test_the_schema_is_enums_only_and_matches_the_catalogue(self):
        schema = D.director_schema(DARK_IDS)
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertEqual(set(schema["properties"]["archetype"]["enum"]), set(IMPLEMENTED))
        self.assertEqual(set(schema["properties"]["palette"]["enum"]), set(DARK_IDS))
        self.assertEqual(set(schema["properties"]["variant"]["enum"]), {v for r in RECIPES.values() for v in r.variants})
        text = json.dumps(schema)
        for banned in ("maxLength", "minLength", "minimum", "maximum", "pattern", "minItems"):
            self.assertNotIn(banned, text)  # structured outputs do not support these


class VarietyTests(unittest.TestCase):
    def apply(self, over, content, recent=(), rejected=(), config=D.DirectorConfig()):
        choice = D.validate_choice(choice_dict(**over), content, config)
        return D.apply_variety(choice, content, D.records(recent), D.records(rejected), config)

    @staticmethod
    def rec(archetype, palette="midnight", variant=""):
        return {"archetype": archetype, "variant": variant, "palette": palette}

    def test_the_previous_archetype_is_not_repeated_when_there_is_an_alternative(self):
        c = content_of(0)  # comparison, typographic, steps all suit it
        choice, report = self.apply({}, c, recent=[self.rec("steps", "midnight")])
        self.assertNotEqual(choice.archetype, "steps")
        self.assertIn("archetype steps ->", report.adjustments[0])
        self.assertTrue(report.satisfied)
        self.assertIn(choice.archetype, {e["archetype"] for e in D.allowed_designs(c) if e["fit"] != "weak"})

    def test_the_director_keeps_its_choice_when_no_rule_is_broken(self):
        choice, report = self.apply({}, content_of(0), recent=[self.rec("comparison", "midnight"),
                                                                self.rec("typographic", "aurora")])
        self.assertEqual((choice.archetype, choice.palette), ("steps", "graphite"))
        self.assertEqual(report, D.VarietyReport())

    def test_no_archetype_three_times_in_the_latest_six(self):
        c = content_of(0)
        recent = [self.rec("steps", "midnight"), self.rec("comparison", "graphite"), self.rec("steps", "blueprint"),
                  self.rec("typographic", "aurora"), self.rec("comparison", "carbon")]
        choice, report = self.apply({"palette": "midnight"}, c, recent=recent)
        self.assertEqual(choice.archetype, "typographic")  # steps would be a third use; comparison repeats the last
        self.assertTrue(report.satisfied)
        self.assertEqual(sum(r["archetype"] == choice.archetype for r in recent[-5:]) + 1, 2)

    def test_the_window_rule_is_a_window(self):
        c = content_of(0)
        old = [self.rec("steps", "midnight")] * 3  # outside the latest five
        recent = old + [self.rec("comparison", "graphite")] * 0 + [self.rec("typographic", "aurora"),
                                                                    self.rec("typographic", "carbon"),
                                                                    self.rec("comparison", "blueprint"),
                                                                    self.rec("typographic", "midnight"),
                                                                    self.rec("comparison", "aurora")]
        choice, _ = self.apply({}, c, recent=recent)
        self.assertEqual(choice.archetype, "steps")

    def test_the_same_palette_is_not_used_across_the_previous_two_designs(self):
        c = content_of(0)
        for used in (["graphite", "midnight"], ["midnight", "graphite"]):
            choice, report = self.apply({}, c, recent=[self.rec("comparison", used[0]), self.rec("typographic", used[1])])
            self.assertNotIn(choice.palette, used)
            self.assertEqual(PALETTES[choice.palette].mode, "dark")
            self.assertIn("palette graphite ->", report.adjustments[0])
        # a palette used three designs ago is fine
        choice, report = self.apply({}, c, recent=[self.rec("comparison", "graphite"), self.rec("typographic", "aurora"),
                                                   self.rec("comparison", "carbon")])
        self.assertEqual(choice.palette, "graphite")

    def test_a_rejected_design_is_not_repeated(self):
        c = content_of(0)
        rejected = [{"archetype": "steps", "variant": "list", "palette": "graphite"}]
        choice, report = self.apply({}, c, rejected=rejected)
        self.assertNotEqual((choice.archetype, choice.variant, choice.palette), ("steps", "list", "graphite"))
        self.assertEqual(choice.archetype, "steps")  # only the rejected combination moves
        self.assertTrue(report.satisfied)
        self.assertTrue(report.adjustments)

    def test_no_valid_alternative_keeps_a_valid_design_and_says_why(self):
        c = content_of(3)  # only steps and typographic suit it
        recent = [self.rec("typographic", "midnight"), self.rec("steps", "graphite"), self.rec("typographic", "aurora"),
                  self.rec("steps", "carbon"), self.rec("typographic", "blueprint")]
        choice, report = self.apply({"archetype": "typographic", "variant": "editorial", "palette": "midnight"}, c,
                                    recent=recent)
        self.assertIn(choice.archetype, ("steps", "typographic"))
        self.assertFalse(report.satisfied)
        self.assertTrue(any("latest six" in u or "previous post" in u for u in report.unsatisfied), report.unsatisfied)
        parse_spec(D.expand(choice, c), c)  # still a design the engine accepts

    def test_every_palette_used_recently_leaves_the_palette_and_reports_it(self):
        rules = D.VarietyRules(palette_memory=len(DARK_IDS))
        config = D.DirectorConfig(variety=rules)
        recent = [self.rec("comparison", p) for p in DARK_IDS]
        choice, report = self.apply({}, content_of(0), recent=recent, config=config)
        self.assertEqual(choice.palette, "graphite")
        self.assertTrue(any("palette" in u for u in report.unsatisfied))

    def test_every_variant_and_palette_rejected_is_reported_not_forced(self):
        c = content_of(0)
        rejected = [{"archetype": "steps", "variant": v, "palette": p} for v in RECIPES["steps"].variants
                    for p in DARK_IDS]
        choice, report = self.apply({}, c, rejected=rejected)
        self.assertEqual(choice.archetype, "steps")
        self.assertTrue(any("rejected" in u for u in report.unsatisfied))

    def test_rules_can_be_switched_off(self):
        off = D.DirectorConfig(variety=D.VarietyRules(avoid_previous_archetype=False, palette_memory=0,
                                                      max_archetype_uses=99, avoid_rejected=False))
        recent = [self.rec("steps", "graphite")] * 5
        choice, report = self.apply({}, content_of(0), recent=recent,
                                    rejected=[{"archetype": "steps", "variant": "list", "palette": "graphite"}],
                                    config=off)
        self.assertEqual((choice.archetype, choice.variant, choice.palette), ("steps", "list", "graphite"))
        self.assertEqual(report, D.VarietyReport())

    def test_variety_never_picks_a_design_the_post_cannot_use(self):
        rng = random.Random(7)
        for _ in range(120):
            c = content_of(rng.randrange(4))
            recent = [self.rec(rng.choice(IMPLEMENTED), rng.choice(DARK_IDS)) for _ in range(rng.randrange(8))]
            ok = [(e["archetype"], v) for e in D.allowed_designs(c) if e["fit"] != "weak" for v in e["variants"]]
            arch, variant = rng.choice(ok)
            mood = "technical" if arch in ("code_spotlight", "workflow") else "editorial"
            choice, _ = self.apply({"archetype": arch, "variant": variant, "mood": mood,
                                    "background": D.BACKGROUNDS_BY_MOOD[mood][0], "palette": rng.choice(DARK_IDS)},
                                   c, recent=recent)
            self.assertIn((choice.archetype, choice.variant), compatible(c))
            self.assertNotEqual(D.topic_fit(c)[choice.archetype], "weak")
            parse_spec(D.expand(choice, c), c)

    def test_violations_are_named(self):
        recent = D.records([self.rec("steps", "midnight")] * 2)
        rules = D.VarietyRules()
        self.assertEqual(D.variety_violations("steps", "list", "midnight", recent, [], rules),
                         ["previous_archetype", "archetype_window", "palette_recent"])
        self.assertEqual(D.variety_violations("comparison", "columns", "aurora", recent, [], rules), [])


class DirectTests(unittest.TestCase):
    def test_a_valid_reply_becomes_a_design(self):
        c = content_of(0)
        client = Scripted(json.dumps(choice_dict()))
        result = D.direct(c, client)
        self.assertEqual((result.source, result.reason_code), ("director", ""))
        self.assertEqual(client.calls, 1)
        self.assertEqual(result.design.archetype, "steps")
        self.assertEqual(result.meta()["director"], "director")
        self.assertEqual(result.choice.rationale, "Steps suit a list.")  # in memory for this run only
        self.assertNotIn("director_rationale", result.meta())
        self.assertNotIn("director_concept", result.meta())
        self.assertEqual(result.meta()["director_mood"], "editorial")
        self.assertNotIn("director_fallback", result.meta())

    def test_every_bad_reply_falls_back_to_the_rule_based_design(self):
        c = content_of(0)
        expected = pick_spec(c, [])
        bad = {"empty": None, "not_json": "I would pick steps.", "not_object": "[1]", "malformed": 7,
               "missing_fields": {"archetype": "steps"}, "schema": choice_dict(extra=1),
               "unsupported": choice_dict(archetype="architecture"),
               "combination": choice_dict(variant="row"),
               "unsuitable": choice_dict(archetype="code_spotlight", variant="top", mood="technical",
                                         background="grid"),  # this post has no code
               "inconsistent": choice_dict(mood="minimal", background="grid")}
        for code, reply in bad.items():
            client = Scripted(reply)
            result = D.direct(c, client)
            self.assertEqual(result.source, "rules", code)
            self.assertEqual(client.calls, 1, code)  # one request, no retry, no correction loop
            self.assertEqual(result.spec, expected, code)  # exactly the existing rule-based selection
            self.assertIsNone(result.choice)
            self.assertEqual(result.meta()["director"], "rules")
            self.assertTrue(result.reason, code)
            self.assertEqual(result.reason_code, "combination" if code == "unsuitable" else code)
            self.assertEqual(parse_spec(result.spec, c), result.design)

    def test_unsuitable_and_combination_codes(self):
        c = content_of(3)
        self.assertEqual(D.direct(c, Scripted(choice_dict(archetype="comparison", variant="columns"))).reason_code,
                         "unsuitable")
        self.assertEqual(D.direct(c, Scripted(choice_dict(variant="quadrant"))).reason_code, "combination")

    def test_a_client_that_raises_is_a_fallback_not_a_crash(self):
        for exc in (RuntimeError("boom"), TimeoutError("slow"), ValueError("x"), KeyError("k")):
            client = Scripted(exc)
            result = D.direct(content_of(0), client)
            self.assertEqual((result.source, result.reason_code, client.calls), ("rules", "client_error", 1))
            self.assertIn(type(exc).__name__, result.reason)

    def test_no_client_is_the_rule_based_design(self):
        c = content_of(1)
        result = D.direct(c, None)
        self.assertEqual((result.source, result.reason_code), ("rules", "no_client"))
        self.assertEqual(result.spec, pick_spec(c, []))

    def test_the_fallback_is_the_existing_picker_with_the_same_history(self):
        c = content_of(0)
        recent = [{"archetype": "steps", "variant": "list", "palette": "midnight", "background": "glow",
                   "scale": "balanced"}]
        result = D.direct(c, Scripted("nope"), recent=recent)
        self.assertEqual(result.spec, pick_spec(c, recent))
        self.assertEqual(D.direct(c, Scripted("nope"), recent=recent).spec, result.spec)  # deterministic

    def test_a_layout_that_cannot_be_drawn_never_reaches_the_renderer(self):
        c = content_of(2)  # code plus five long flow labels: a workflow cannot hold its labels at 24 px
        reply = choice_dict(archetype="workflow", variant="row", mood="technical", background="grid")
        result = D.direct(c, Scripted(reply))
        self.assertEqual((result.source, result.reason_code), ("rules", "layout"))
        render_any(result.design, c, TG_CARD, draw=False)
        unchecked = D.direct(c, Scripted(reply), config=D.DirectorConfig(check_layout=False))
        self.assertEqual(unchecked.source, "director")

    def test_a_bug_while_checking_is_a_fallback_too(self):
        with mock.patch.object(D, "expand", side_effect=RuntimeError("bug")):
            result = D.direct(content_of(0), Scripted(choice_dict()))
        self.assertEqual((result.source, result.reason_code), ("rules", "error"))

    def test_a_spec_that_the_engine_rejects_falls_back(self):
        real = D.parse_spec
        calls = []

        def reject_the_first(spec, content):  # the Director's spec is refused; the rule-based one is parsed normally
            calls.append(1)
            if len(calls) == 1:
                raise SpecError(["engine says no"])
            return real(spec, content)

        with mock.patch.object(D, "parse_spec", reject_the_first):
            result = D.direct(content_of(0), Scripted(choice_dict()))
        self.assertEqual((result.source, result.reason_code), ("rules", "spec"))
        self.assertIn("engine says no", result.reason)

    def test_the_director_adjusts_for_variety_and_says_so(self):
        c = content_of(0)
        recent = [{"archetype": "steps", "variant": "list", "palette": "graphite"}]
        result = D.direct(c, Scripted(choice_dict()), recent=recent)
        self.assertEqual(result.source, "director")
        self.assertNotEqual(result.design.archetype, "steps")
        self.assertNotEqual(result.design.palette, "graphite")
        self.assertEqual(len(result.meta()["director_adjustments"]), 2)
        self.assertEqual(result.meta()["director_adjustments"], ["archetype_changed", "palette_changed"])
        self.assertTrue(all("->" in note for note in result.variety.adjustments), "the readable notes stay in memory")

    def test_garbage_history_entries_are_ignored(self):
        result = D.direct(content_of(0), Scripted(choice_dict()), recent=[None, "x", 3, {"nope": 1}, {"archetype": ""}],
                          rejected=[[], None])
        self.assertEqual(result.source, "director")
        self.assertEqual(result.variety, D.VarietyReport())


class ClientBoundaryTests(unittest.TestCase):
    def test_the_request_carries_the_schema_and_the_configured_model(self):
        c = content_of(0)
        client = Scripted(json.dumps(choice_dict()))
        D.direct(c, client, config=D.DirectorConfig(model="some-model-id", max_tokens=777))
        request = client.requests[0]
        self.assertEqual((request.model, request.max_tokens), ("some-model-id", 777))
        self.assertEqual(json.loads(request.user), request.payload)
        self.assertEqual(request.schema, D.director_schema(DARK_IDS))
        self.assertIn("Never write or\nchange the post's words", request.system)

    def test_no_model_is_chosen_here(self):
        client = Scripted(json.dumps(choice_dict()))
        D.direct(content_of(0), client)
        self.assertIsNone(client.requests[0].model)
        self.assertIsNone(D.DirectorConfig().model)
        source = read("autopost", "design", "director.py").lower()
        for name in ("claude-", "sonnet", "haiku", "opus", "gpt"):
            self.assertNotIn(name, source)

    def test_the_request_holds_the_least_the_director_needs(self):
        c = content_of(2)
        text = D.build_request(D.build_input(c)).user
        for hidden in (*c.code, *(p.body for p in c.points), c.handle):
            self.assertNotIn(hidden, text)
        for shown in (c.title, c.subtitle, c.try_it, c.tag, *(p.head for p in c.points), *c.flow):
            self.assertIn(json.dumps(shown, ensure_ascii=False)[1:-1], text)
        post = D.build_input(c).payload()["post"]
        self.assertEqual(post["code"]["lines"], len(c.code))
        self.assertEqual(post["point_body_chars"], [len(p.body) for p in c.points])
        self.assertEqual(D.build_input(c).objective, c.subtitle)

    def test_recent_and_rejected_designs_are_passed_on_latest_first_window(self):
        recent = [{"archetype": a, "variant": "x", "palette": "midnight"} for a in ("steps",) * 4 + ("workflow",) * 5]
        payload = D.build_input(content_of(0), recent=recent, rejected=[{"archetype": "typographic"}]).payload()
        self.assertEqual(len(payload["recent_designs"]), 6)
        self.assertEqual(payload["recent_designs"][-1]["archetype"], "workflow")
        self.assertEqual(payload["rejected_designs"][0]["archetype"], "typographic")
        self.assertEqual(payload["variety_rules"]["palette_not_in_latest"], 2)

    def test_the_request_is_deterministic_json(self):
        a = D.build_request(D.build_input(content_of(1)))
        b = D.build_request(D.build_input(content_of(1)))
        self.assertEqual(a.user, b.user)

    def test_a_client_is_called_once_per_post_with_a_dict_or_text_reply(self):
        for reply in (choice_dict(), json.dumps(choice_dict())):
            client = Scripted(reply)
            self.assertEqual(D.direct(content_of(0), client).source, "director")
            self.assertEqual(client.calls, 1)


class HistoryReachesTheRequestTests(unittest.TestCase):
    """P1.3-1b-2a correction: direct() turned `recent` and `rejected` into records and then build_input() threw them away
    (a record is not a dict), so the Director's request always listed no earlier or rejected designs."""

    def test_recent_and_rejected_designs_are_in_the_request(self):
        client = Scripted(choice_dict())
        recent = [{"archetype": "typographic", "variant": "hero", "palette": "midnight", "background": "glow", "scale": 1}]
        rejected = [{"archetype": "steps", "variant": "list", "palette": "graphite"}]
        D.direct(content_of(0), client, recent=recent, rejected=rejected)
        payload = client.requests[0].payload
        self.assertEqual([r["archetype"] for r in payload["recent_designs"]], ["typographic"])
        self.assertEqual(payload["recent_designs"][0]["palette"], "midnight")
        self.assertEqual([(r["archetype"], r["variant"], r["palette"]) for r in payload["rejected_designs"]],
                         [("steps", "list", "graphite")])

    def test_a_record_passes_through_records_unchanged(self):
        record = D.DesignRecord("steps", "list", "graphite")
        self.assertIs(D.DesignRecord.from_meta(record), record)
        self.assertEqual(D.records([record, {"archetype": "workflow"}, None]), [record, D.DesignRecord("workflow")])


class OfflineAndCopyTests(unittest.TestCase):
    def test_the_module_imports_nothing_that_can_reach_the_network(self):
        tree = ast.parse(read("autopost", "design", "director.py"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                imported.add((node.module or "").split(".")[0])
        banned = {"anthropic", "openai", "requests", "httpx", "urllib", "http", "socket", "ssl", "subprocess", "os",
                  "aiohttp", "urllib3"}
        self.assertEqual(imported & banned, set(), imported)

    def test_directing_makes_no_connection_even_when_everything_fails(self):
        def refuse(*a, **k):
            raise AssertionError("network access attempted")

        with mock.patch.object(socket.socket, "connect", refuse), mock.patch.object(socket, "create_connection", refuse), \
                mock.patch.object(socket, "getaddrinfo", refuse):
            for reply in (choice_dict(), "junk", None, RuntimeError("x")):
                self.assertTrue(D.direct(content_of(0), Scripted(reply)).design)
            self.assertTrue(D.direct(content_of(0), None).design)

    def test_the_pipeline_reaches_the_director_only_through_the_flagged_design_step(self):
        # P1.3-1b-2a: main.py may use the Director only via autopost.design.design_step (strict-OFF flag, dry runs only);
        # it never imports the Director, the Anthropic client or the budget directly.
        text = read("main.py")
        self.assertIn("design_step", text)
        self.assertNotRegex(text, r"design\.director|design import director|anthropic_client|design\.budget|design import budget")
        for name in os.listdir(os.path.join(ROOT, "autopost")):
            if name.endswith(".py"):
                text = read("autopost", name)
                self.assertNotRegex(text, r"design\.director|from \.design import director|from \. import director", name)

    def test_the_director_cannot_change_the_posts_words(self):
        c = content_of(2)
        before = (c, c.required(), c.optional())
        evil = choice_dict(concept="<script>alert(1)</script> NEW TITLE", rationale="Rewrite: Buy now! & <b>x</b>")
        result = D.direct(c, Scripted(evil), recent=[], config=D.DirectorConfig(check_layout=False))
        self.assertEqual(result.source, "director")
        self.assertEqual((c, c.required(), c.optional()), before)
        drawn = render_any(result.design, c, TG_CARD)
        svg = drawn.svg
        self.assertNotIn("NEW TITLE", svg)
        self.assertNotIn("script", svg.lower())
        self.assertNotIn("Buy now", svg)
        self.assertEqual([w for w in drawn.warnings if getattr(w, "severity", "") == "block"], [])

    def test_a_reply_that_carries_copy_is_refused(self):
        for field_name in ("title", "subtitle", "text", "points", "code", "svg", "font", "x", "color"):
            result = D.direct(content_of(0), Scripted(choice_dict(**{field_name: "Replacement"})))
            self.assertEqual((result.source, result.reason_code), ("rules", "schema"), field_name)


class CompatibilityTests(unittest.TestCase):
    def test_director_designs_render_in_the_existing_engine_and_pass_qa(self):
        for i in range(4):
            c = content_of(i)
            for entry in D.allowed_designs(c):
                if entry["fit"] == "weak":
                    continue
                mood = "technical" if entry["archetype"] in ("code_spotlight", "workflow") else "editorial"
                reply = choice_dict(archetype=entry["archetype"], variant=entry["variants"][0], mood=mood,
                                    background=D.BACKGROUNDS_BY_MOOD[mood][0], palette="blueprint")
                result = D.direct(c, Scripted(reply))
                drawn = render_any(result.design, c, TG_CARD)
                self.assertTrue(drawn.png.startswith(b"\x89PNG"))
                self.assertEqual([w for w in drawn.warnings if getattr(w, "severity", "") == "block"], [])

    def test_the_telegram_adapter_accepts_the_directors_spec(self):
        s = SYNTHETIC[1]
        c = content_of(1)
        result = D.direct(c, Scripted(json.dumps(choice_dict(palette="aurora"))))
        png, note, meta = design_card(s["card"], tag=s["tag"], pillar_key=s["pillar"], handle=HANDLE,
                                      try_it=s["try_it"], spec=result.spec)
        self.assertIsNotNone(png)
        self.assertEqual((note, meta["director"], meta["palette"]), ("", "spec", "aurora"))

    def test_the_result_is_deterministic(self):
        c = content_of(0)
        recent = [{"archetype": "steps", "variant": "list", "palette": "graphite"}]
        a = D.direct(c, Scripted(choice_dict()), recent=recent)
        b = D.direct(c, Scripted(choice_dict()), recent=recent)
        self.assertEqual((a.spec, a.choice, a.variety), (b.spec, b.choice, b.variety))

    def test_a_feed_whose_director_always_says_steps_is_still_varied(self):
        """The worst-case Director: the same layout and palette every time. The variety layer spreads the feed."""
        rng = random.Random(11)
        recent, archetypes, palettes, satisfied, contents = [], [], [], [], []

        def usable(c):
            return [e["archetype"] for e in D.allowed_designs(c) if e["fit"] != "weak"]

        def cost(before, archetype, c):
            history = D.records({"archetype": a} for a in before)
            return len(D.variety_violations(archetype, "", "", history, [], D.VarietyRules(palette_memory=0)))

        for n in range(30):
            kind = rng.choice(("plain", "code", "flow", "vs"))
            c = {"plain": lambda: make_content(n, points=rng.choice((3, 4, 5))),
                 "code": lambda: make_content(n, code=("pip install x",), flow=("A", "B", "C")),
                 "flow": lambda: make_content(n, flow=("Plan", "Act", "Check")),
                 "vs": lambda: make_content(n, title="A vs B", points=3)}[kind]()
            result = D.direct(c, Scripted(choice_dict()), recent=recent)
            self.assertEqual(parse_spec(result.spec, c), result.design)
            self.assertEqual(result.source, "director", (n, result.reason))
            recent.append({"archetype": result.design.archetype, "variant": result.design.variant,
                           "palette": result.design.palette})
            archetypes.append(result.design.archetype)
            palettes.append(result.design.palette)
            satisfied.append(result.variety.satisfied)
            contents.append(c)
        for k in range(1, 30):
            self.assertNotEqual(archetypes[k], archetypes[k - 1], (k, archetypes))
            self.assertNotIn(palettes[k], palettes[max(0, k - 2):k], (k, palettes))
        for k in range(30):
            window = archetypes[max(0, k - 5):k + 1]
            if window.count(archetypes[k]) > 2:  # allowed only when nothing better could draw the post
                self.assertFalse(satisfied[k])
                best = min(cost(archetypes[:k], a, contents[k]) for a in usable(contents[k]))
                self.assertEqual(cost(archetypes[:k], archetypes[k], contents[k]), best, (k, window))
        self.assertGreaterEqual(len(set(archetypes)), 4)

    def test_random_directors_never_get_an_invalid_design_to_the_engine(self):
        rng = random.Random(20261218)
        outcomes = {"director": 0, "rules": 0}
        for _ in range(250):
            c = content_of(rng.randrange(4))
            recent = [{"archetype": rng.choice(IMPLEMENTED), "variant": "", "palette": rng.choice(list(PALETTES))}
                      for _ in range(rng.randrange(8))]
            arch = rng.choice(IMPLEMENTED) if rng.random() < 0.9 else rng.choice(("architecture", "bogus"))
            variants = RECIPES[arch].variants if arch in RECIPES else ("zzz",)
            mood = rng.choice(D.MOODS)
            reply = choice_dict(
                archetype=arch, variant=rng.choice(variants) if rng.random() < 0.85 else "zzz",
                palette=rng.choice(list(DARK_IDS) if rng.random() < 0.85 else list(PALETTES) + ["neon"]), mood=mood,
                background=rng.choice(D.BACKGROUNDS_BY_MOOD[mood] if rng.random() < 0.9 else ("grid", "solid")),
                flow_strip=rng.choice(D.FLOW_STRIPS), try_it=rng.choice(D.TRY_ITS),
                scale=rng.choice(D.SCALES), rationale="ok" if rng.random() < 0.95 else "")
            result = D.direct(c, Scripted(reply if rng.random() < 0.5 else json.dumps(reply) if rng.random() < 0.9
                                          else "{"), recent=recent)
            outcomes[result.source] += 1
            self.assertEqual(parse_spec(result.spec, c), result.design)
            if result.source == "director":
                self.assertEqual(PALETTES[result.design.palette].mode, "dark")
                self.assertIn((result.design.archetype, result.design.variant), compatible(c))
                self.assertNotEqual(D.topic_fit(c)[result.design.archetype], "weak")
            render(result.design, c, TG_CARD, draw=False) if result.source == "director" else None
        self.assertGreater(outcomes["director"], 50)
        self.assertGreater(outcomes["rules"], 20)


class SizeLimitTests(unittest.TestCase):
    """Oversized replies, fields and inputs are rejected whole (never cut) and the rule-based design is used."""

    def padded(self, size: int) -> str:
        text = json.dumps(choice_dict())
        return text + " " * (size - len(text))

    def assert_rules(self, result, code, content=None):
        self.assertEqual((result.source, result.reason_code), ("rules", code), result.reason)
        self.assertEqual(result.spec, pick_spec(content or content_of(0), []))  # the existing deterministic fallback

    def test_the_limits_are_explicit_constants(self):
        for name in ("MAX_RESPONSE_CHARS", "MAX_RESPONSE_FIELDS", "MAX_FIELD_CHARS", "CONCEPT_HARD_MAX",
                     "RATIONALE_HARD_MAX", "CONCEPT_MAX", "RATIONALE_MAX", "INPUT_LIMITS", "MAX_HISTORY_ITEMS",
                     "MAX_RECORD_FIELD_CHARS"):
            self.assertTrue(hasattr(D, name), name)
        self.assertGreater(D.MAX_RESPONSE_CHARS, 4 * len(json.dumps(choice_dict())))  # a normal reply fits easily
        self.assertGreaterEqual(D.MAX_FIELD_CHARS, max(len(v) for v in IMPLEMENTED))
        self.assertGreaterEqual(D.MAX_RESPONSE_FIELDS, len(choice_dict()))
        self.assertLess(D.CONCEPT_MAX, D.CONCEPT_HARD_MAX)
        self.assertLess(D.RATIONALE_MAX, D.RATIONALE_HARD_MAX)

    def test_response_size_boundary(self):
        at = self.padded(D.MAX_RESPONSE_CHARS)
        self.assertEqual(len(at), D.MAX_RESPONSE_CHARS)
        self.assertEqual(D.direct(content_of(0), Scripted(at)).source, "director")  # exactly at the limit is accepted
        over = self.padded(D.MAX_RESPONSE_CHARS) + " "
        client = Scripted(over)
        self.assert_rules(D.direct(content_of(0), client), "oversized_response")
        self.assertEqual(client.calls, 1)

    def test_a_huge_reply_is_rejected_before_it_is_parsed(self):
        huge = "{" + '"a": 1, ' * 5_000_000 + "}"  # about 40 MB
        with mock.patch.object(D.json, "loads", side_effect=AssertionError("parsed an oversized reply")):
            self.assert_rules(D.direct(content_of(0), Scripted(huge)), "oversized_response")
            self.assert_rules(D.direct(content_of(0), Scripted(huge.encode())), "oversized_response")
            self.assert_rules(D.direct(content_of(0), Scripted("x" * (D.MAX_RESPONSE_CHARS + 1))), "oversized_response")

    def test_oversized_dict_replies(self):
        big = choice_dict(extra="y" * (D.MAX_RESPONSE_CHARS + 10))  # unknown field and too big: size is checked first
        self.assert_rules(D.direct(content_of(0), Scripted(big)), "oversized_response")
        many = {**choice_dict(), **{f"k{i}": 1 for i in range(D.MAX_RESPONSE_FIELDS)}}
        self.assert_rules(D.direct(content_of(0), Scripted(many)), "oversized_response")
        nested = choice_dict(concept={"a": ["b" * 100] * 200})
        self.assert_rules(D.direct(content_of(0), Scripted(nested)), "oversized_response")
        self.assert_rules(D.direct(content_of(0), Scripted({"a": {1, 2}})), "malformed")  # not JSON data
        loop = {}
        loop["self"] = loop
        self.assert_rules(D.direct(content_of(0), Scripted(loop)), "malformed")

    def test_malformed_and_cut_off_json_never_becomes_a_decision(self):
        text = json.dumps(choice_dict())
        for cut in range(1, len(text)):
            with self.assertRaises(D.DirectorError, msg=text[:cut]) as ctx:
                D.parse_response(text[:cut])
            self.assertEqual(ctx.exception.code, "not_json")
        for broken in (text[:-1], text + "}", text + " trailing", "```json\n" + text + "\n```", text.replace('"', "'")):
            self.assert_rules(D.direct(content_of(0), Scripted(broken)), "not_json")

    def test_deeply_nested_json_is_not_json_and_does_not_crash(self):
        deep = "[" * 3000 + "]" * 3000
        self.assertLess(len(deep), D.MAX_RESPONSE_CHARS)
        # How deep json.loads can go is the interpreter's C recursion limit: about 1000 on 3.11, but on 3.12 it is 3000 on
        # Windows and 10000 on Linux. So 3000 levels is "not_json" (RecursionError) on some and a parsed list, refused as
        # "not_object", on others. Either way the reply is rejected whole and the rules fallback is used.
        result = D.direct(content_of(0), Scripted(deep))
        self.assertIn(result.reason_code, ("not_json", "not_object"))
        self.assert_rules(result, result.reason_code)
        nested = '{"a":' * 1200 + "1" + "}" * 1200  # valid JSON, but not a Director reply
        self.assertIn(D.direct(content_of(0), Scripted(nested)).reason_code, ("missing_fields", "malformed", "not_json", "oversized_response"))

    def test_enum_field_and_key_length_boundary(self):
        c = content_of(0)
        at = "x" * D.MAX_FIELD_CHARS
        with self.assertRaises(D.DirectorError) as ctx:  # at the limit: a normal "unsupported value", not oversized
            D.validate_choice(choice_dict(palette=at), c)
        self.assertEqual(ctx.exception.code, "unsupported")
        for key in ("archetype", "variant", "palette", "mood", "background", "scale", "emphasis", "icons", "flow_strip",
                    "try_it", "intensity"):
            with self.assertRaises(D.DirectorError, msg=key) as ctx:
                D.validate_choice(choice_dict(**{key: at + "x"}), c)
            self.assertEqual(ctx.exception.code, "oversized_field", key)
            self.assertNotIn(at, " ".join(ctx.exception.issues))  # the oversized value is not echoed
        with self.assertRaises(D.DirectorError) as ctx:
            D.validate_choice({**choice_dict(), at + "x": 1}, c)
        self.assertEqual(ctx.exception.code, "oversized_field")
        self.assert_rules(D.direct(c, Scripted(choice_dict(archetype="z" * 5000))), "oversized_field")

    def test_concept_and_rationale_boundaries(self):
        c = content_of(0)
        cases = ((D.CONCEPT_MAX, D.CONCEPT_MAX), (D.CONCEPT_MAX + 1, D.CONCEPT_MAX), (D.CONCEPT_HARD_MAX, D.CONCEPT_MAX))
        for n, kept in cases:
            self.assertEqual(len(D.validate_choice(choice_dict(concept="c" * n), c).concept), kept, n)
        for n, kept in ((D.RATIONALE_MAX, D.RATIONALE_MAX), (D.RATIONALE_MAX + 1, D.RATIONALE_MAX),
                        (D.RATIONALE_HARD_MAX, D.RATIONALE_MAX)):
            self.assertEqual(len(D.validate_choice(choice_dict(rationale="r" * n), c).rationale), kept, n)
        for field_name, limit in (("concept", D.CONCEPT_HARD_MAX), ("rationale", D.RATIONALE_HARD_MAX)):
            with self.assertRaises(D.DirectorError, msg=field_name) as ctx:
                D.validate_choice(choice_dict(**{field_name: "z" * (limit + 1)}), c)
            self.assertEqual(ctx.exception.code, "oversized_field", field_name)
            self.assert_rules(D.direct(c, Scripted(choice_dict(**{field_name: "z" * (limit + 1)}))), "oversized_field")

    def test_only_display_text_is_ever_cut_and_a_choice_cannot_be_oversized(self):
        c = content_of(0)
        choice = D.validate_choice(choice_dict(concept="c" * 500, rationale="r" * 900), c)
        decision = {k: v for k, v in choice.as_dict().items() if k not in ("concept", "rationale")}
        self.assertEqual(decision, {k: v for k, v in choice_dict().items() if k not in ("concept", "rationale")})
        with self.assertRaises(D.DirectorError) as ctx:
            replace(choice, concept="c" * (D.CONCEPT_MAX + 1))
        self.assertEqual(ctx.exception.code, "oversized_field")
        with self.assertRaises(D.DirectorError):
            replace(choice, palette="p" * (D.MAX_FIELD_CHARS + 1))

    def test_input_limits_at_the_boundary_pass_and_over_it_nothing_is_sent(self):
        stress = content_of(2)  # every card field at its maximum length
        self.assertEqual(D.input_issues(stress), [])
        client = Scripted(json.dumps(choice_dict()))
        self.assertEqual(D.direct(stress, client).source, "director")
        self.assertEqual(client.calls, 1)
        points = stress.points
        at_limit = replace(stress, title="t" * TITLE_MAX, subtitle="s" * SUBTITLE_MAX, tag="t" * 40, try_it="t" * 300,
                           points=(replace(points[0], head="h" * HEAD_MAX, body="b" * BODY_MAX),) + points[1:],
                           flow=("x" * 16,) * 5, highlight=("h" * 40,) * 3, code=("x" * 56,) * 3)
        self.assertEqual(D.input_issues(at_limit), [])
        self.assertEqual(D.direct(at_limit, Scripted(json.dumps(choice_dict()))).requested is not None, True)
        too_big = {
            "title": replace(stress, title="t" * (TITLE_MAX + 1)),
            "subtitle": replace(stress, subtitle="s" * (SUBTITLE_MAX + 1)),
            "tag": replace(stress, tag="t" * 41),
            "pillar": replace(stress, pillar_key="p" * 33),
            "try_it": replace(stress, try_it="t" * 301),
            "head": replace(stress, points=(replace(points[0], head="h" * (HEAD_MAX + 1)),) + points[1:]),
            "body": replace(stress, points=(replace(points[0], body="b" * (BODY_MAX + 1)),) + points[1:]),
            "points": replace(stress, points=points + points[:1]),
            "flow label": replace(stress, flow=("x" * 17,) + stress.flow[1:]),
            "flow count": replace(stress, flow=stress.flow + ("More",)),
            "highlight": replace(stress, highlight=("a", "b", "c", "d")),
            "highlight word": replace(stress, highlight=("h" * 41,)),
            "code lines": replace(stress, code=stress.code + ("x",)),
            "code width": replace(stress, code=("x" * 57,)),
        }
        self.assertTrue(D.input_issues(too_big.pop("highlight")))  # the engine's own spec limit also refuses 4 words
        for name, content in too_big.items():
            client = Scripted(json.dumps(choice_dict()))
            result = D.direct(content, client)
            self.assertEqual((result.source, result.reason_code, client.calls), ("rules", "oversized_input", 0), name)
            self.assertEqual(result.spec, pick_spec(content, []), name)
            self.assertTrue(D.input_issues(content), name)
            self.assertIsNone(result.requested, name)

    def test_oversized_input_is_never_cut(self):
        long_title = replace(content_of(0), title="T" * 500)
        before = long_title
        result = D.direct(long_title, Scripted(json.dumps(choice_dict())))
        self.assertEqual(long_title, before)
        self.assertEqual(result.reason_code, "oversized_input")
        self.assertNotIn("T" * 500, json.dumps(result.meta()))

    def test_history_is_bounded(self):
        many = [{"archetype": "steps", "palette": "midnight"}] * 100_000
        with mock.patch.object(D.DesignRecord, "from_meta", wraps=D.DesignRecord.from_meta) as parse:
            records = D.records(many)
        self.assertEqual(len(records), D.MAX_HISTORY_ITEMS)
        self.assertEqual(parse.call_count, D.MAX_HISTORY_ITEMS)  # the rest was never read
        self.assertEqual(len(D.records(iter(many))), D.MAX_HISTORY_ITEMS)
        self.assertEqual(D.records(5), [])
        long = "x" * (D.MAX_RECORD_FIELD_CHARS + 1)
        for bad in ({"archetype": long}, {"archetype": "steps", "palette": long}, {"archetype": "steps", "variant": ["a"]},
                    {"archetype": "steps", "scale": {"a": 1}}, {"archetype": "steps", "background": True}):
            self.assertEqual(D.records([bad]), [], bad)
        ok = D.records([{"archetype": "steps", "palette": "x" * D.MAX_RECORD_FIELD_CHARS, "scale": 0.92}])
        self.assertEqual((len(ok), ok[0].scale), (1, "0.92"))  # design_meta stores the scale as a number
        payload = D.build_input(content_of(0), recent=many, rejected=many).payload()
        self.assertLessEqual(len(payload["recent_designs"]), 6)
        self.assertLessEqual(len(D.build_request(D.build_input(content_of(0), recent=many)).user), 20_000)

    def test_a_request_stays_small_for_the_largest_allowed_post(self):
        request = D.build_request(D.build_input(content_of(2)))
        self.assertLess(len(request.user), 6_000)


class MoodSemanticsTests(unittest.TestCase):
    """`mood` records the direction and limits the background; it does not change what the engine draws."""

    def test_mood_is_recorded_as_the_specs_style(self):
        c = content_of(0)
        for mood in D.MOODS:
            bg = D.BACKGROUNDS_BY_MOOD[mood][0]
            result = D.direct(c, Scripted(choice_dict(mood=mood, background=bg)))
            self.assertEqual((result.spec["style"], result.meta()["director_mood"]), (mood, mood))

    def test_mood_limits_the_background(self):
        c = content_of(0)
        for mood, backgrounds in D.BACKGROUNDS_BY_MOOD.items():
            for bg in ("solid", "gradient", "grid", "dots", "glow"):
                reply = choice_dict(mood=mood, background=bg)
                if bg in backgrounds:
                    self.assertEqual(D.validate_choice(reply, c).background, bg)
                else:
                    with self.assertRaises(D.DirectorError) as ctx:
                        D.validate_choice(reply, c)
                    self.assertEqual(ctx.exception.code, "inconsistent")

    def test_mood_alone_does_not_change_the_drawn_card(self):
        c = content_of(0)
        drawn = {}
        for mood in ("editorial", "technical", "cinematic"):  # all allow the gradient background
            result = D.direct(c, Scripted(choice_dict(mood=mood, background="gradient")))
            self.assertEqual(result.spec["style"], mood)
            drawn[mood] = render(result.design, c, TG_CARD).svg
        self.assertEqual(len(set(drawn.values())), 1)

    def test_the_documentation_says_so(self):
        doc = read("docs", "design-director.md")
        self.assertIn("What `mood` does today", doc)
        self.assertIn("does **not** independently change what the rendering engine draws", doc)
        for text in (read("docs", "architecture.md"), read("README.md")):
            self.assertIn("mood", text)
        self.assertIn("does not change the drawing yet", " ".join(read("README.md").split()))


if __name__ == "__main__":
    unittest.main()
