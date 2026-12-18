"""DesignSpec schema, validator, content refs and spec-to-content checks (P1.3-1a)."""
import copy
import unittest

from autopost.card import CardSpec, Point
from autopost.design.fallback import make_spec
from autopost.design.spec import (IMPLEMENTED, SCHEMA, Content, SpecError, parse_spec, ref_exists, schema_issues,
                                  shape_issues)

CARD = CardSpec(
    title="Diagnose RAG failures with four Ragas metrics",
    subtitle="Split retrieval problems from generation problems",
    points=(Point("Build a small dataset", "Collect questions and answers.", "search"),
            Point("Score retrieval", "Context precision and recall."),
            Point("Score generation", "Faithfulness and relevancy.", "fact_check")),
    code=("pip install ragas",),
    flow=("Dataset", "Score", "Fix"),
    highlight=("RAG",),
)


def content(**over):
    c = Content.from_card(CARD, tag="⚙️ Agent workflow", pillar_key="workflows", handle="@AgenticAIGenAI",
                          try_it="Run it on 10 questions")
    return c if not over else Content(**{**c.__dict__, **over})


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.spec = make_spec("steps", "list", "midnight", content())

    def test_generated_spec_is_valid(self):
        self.assertEqual(schema_issues(self.spec), [])

    def test_unknown_field_rejected(self):
        self.spec["colour"] = "red"
        self.assertTrue(any("unknown field 'colour'" in i for i in schema_issues(self.spec)))

    def test_missing_required_field(self):
        del self.spec["palette"]
        self.assertTrue(any("missing 'palette'" in i for i in schema_issues(self.spec)))

    def test_enum_and_const(self):
        self.spec["archetype"] = "poster"
        self.spec["spec_version"] = 2
        issues = schema_issues(self.spec)
        self.assertTrue(any("spec.archetype" in i for i in issues))
        self.assertTrue(any("spec.spec_version" in i for i in issues))

    def test_bad_ref_pattern(self):
        self.spec["frames"][0]["blocks"].append({"component": "title", "text_ref": "caption"})
        self.assertTrue(any("wrong form" in i for i in schema_issues(self.spec)))

    def test_array_limits(self):
        self.spec["frames"] = []
        self.assertTrue(any("at least 1" in i for i in schema_issues(self.spec)))
        self.spec["frames"] = [copy.deepcopy(make_spec("steps", "list", "midnight", content())["frames"][0])] * 6
        self.assertTrue(any("at most 5" in i for i in schema_issues(self.spec)))

    def test_concept_length(self):
        self.spec["concept"] = "x" * 141
        self.assertTrue(any("longer than 140" in i for i in schema_issues(self.spec)))

    def test_bool_is_not_an_enum_number(self):
        self.spec["typography"]["title_weight"] = True
        self.assertTrue(schema_issues(self.spec))

    def test_schema_lists_every_archetype_used(self):
        for archetype in IMPLEMENTED:
            self.assertIn(archetype, SCHEMA["properties"]["archetype"]["enum"])


class ContentTests(unittest.TestCase):
    def test_from_card_cleans_text(self):
        c = content()
        self.assertEqual(c.tag, "Agent workflow")  # emoji dropped, as on every card
        self.assertEqual(c.points[0].icon, "search")

    def test_required_and_optional(self):
        c = content()
        req = c.required()
        self.assertEqual(req["title"], CARD.title)
        self.assertEqual(req["points[2].body"], "Faithfulness and relevancy.")
        self.assertEqual(req["code[0]"], "pip install ragas")
        self.assertEqual(c.optional(), {"flow[0]": "Dataset", "flow[1]": "Score", "flow[2]": "Fix",
                                        "try_it": "Run it on 10 questions"})

    def test_ref_exists(self):
        c = content()
        for ref in ("title", "points", "points[2].head", "points[*].icon", "flow", "code", "try_it", "highlight[0]"):
            self.assertTrue(ref_exists(ref, c), ref)
        for ref in ("points[3]", "highlight[1]"):
            self.assertFalse(ref_exists(ref, c), ref)
        self.assertFalse(ref_exists("code", content(code=())))


class ParseSpecTests(unittest.TestCase):
    def test_valid_spec_parses(self):
        c = content()
        spec = parse_spec(make_spec("workflow", "row", "aurora", c), c)
        self.assertEqual((spec.archetype, spec.variant, spec.palette), ("workflow", "row", "aurora"))
        self.assertTrue(spec.wants_flow)

    def test_rejections(self):
        c = content()
        cases = {
            "not available yet": lambda s: s.update(archetype="timeline"),
            "variant": lambda s: s.update(variant="zigzag"),
            "not in brand.json": lambda s: s.update(palette="neon"),
            "logo": lambda s: s["branding"].update(logo="corner_bottom_left"),
            "illustrations": lambda s: s.update(illustration={"kind": "abstract_shapes"}),
            "single cards only": lambda s: s.update(frames=s["frames"] * 2),
            "cannot draw": lambda s: s["frames"][0]["blocks"].append({"component": "compare_columns"}),
            "needs the block": lambda s: s["frames"][0].update(
                blocks=[b for b in s["frames"][0]["blocks"] if b["component"] != "step_cards"]),
            "include a code_panel": lambda s: s["frames"][0].update(
                blocks=[b for b in s["frames"][0]["blocks"] if b["component"] != "code_panel"]),
            "emphasis ref": lambda s: s["emphasis"].update(refs=["title"]),
        }
        for expect, mutate in cases.items():
            spec = make_spec("steps", "list", "midnight", c)
            mutate(spec)
            with self.assertRaises(SpecError, msg=expect) as ctx:
                parse_spec(spec, c)
            self.assertTrue(any(expect in i for i in ctx.exception.issues), (expect, ctx.exception.issues))

    def test_ref_to_missing_text_rejected(self):
        c = content(try_it="")
        spec = make_spec("steps", "list", "midnight", content())  # built for content that has try_it
        with self.assertRaises(SpecError) as ctx:
            parse_spec(spec, c)
        self.assertTrue(any("does not have" in i for i in ctx.exception.issues))

    def test_shape_rules(self):
        c = content()
        self.assertEqual(shape_issues("comparison", "columns", c), [])
        self.assertTrue(shape_issues("comparison", "quadrant", c))
        self.assertTrue(shape_issues("workflow", "row", content(flow=())))
        self.assertTrue(shape_issues("code_spotlight", "top", content(code=())))

    def test_no_highlight_means_no_emphasis(self):
        c = content(highlight=())
        self.assertEqual(parse_spec(make_spec("steps", "list", "midnight", c), c).emphasis, "none")


if __name__ == "__main__":
    unittest.main()
