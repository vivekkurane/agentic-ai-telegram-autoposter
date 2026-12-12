"""The read-only evidence scanner and the K4m recovery gates (C-37, C-40, C-43 to C-47, X2 to X7)."""
import json
import sys
import unittest
from unittest import mock

from autopost import evidence, ledgerdoc
from autopost.ledgerio import canon, digest
from tests.lessonfix import PUB, REL, RNOT, RPUB, ident, k4m, owner, record, res, view_of

A, B, X, Y = ident(1), ident(2), ident(5), ident(6)


def quarantine(malformed=(), acks=(), attributions=()):
    return {"slot_id": "lesson-quarantine", "kind": "lesson_quarantine", "malformed": list(malformed), "acks": list(acks),
            "attributions": list(attributions)}


def attr(i, lesson):
    return {"identity": i, "lesson_id": lesson}


def ack(item):
    return {"key": json.loads(k4m(item))}


class ScannerPathsU106(unittest.TestCase):
    def test_identities_tokens_publications_on_both_paths(self):
        entry = owner(X, 1, facts=[PUB(7)])
        f_obj = evidence.scan(entry)  # Path E
        f_str = evidence.scan(json.dumps(entry))  # Path R
        for f in (f_obj, f_str):
            self.assertIn(canon(X), f.identities)
            self.assertIn((canon(X), 7), f.publications)
            self.assertIn(X[3], f.tokens)
            self.assertFalse(f.incomplete)
        self.assertEqual(f_obj.identities, f_str.identities)
        self.assertEqual(evidence.scan(list(X)).identities, (canon(X),))

    def test_plain_values_and_strings(self):
        self.assertFalse(evidence.scan("hello").evidence_bearing)
        self.assertTrue(evidence.scan(X[3]).evidence_bearing)
        self.assertFalse(evidence.scan(42).evidence_bearing)
        self.assertFalse(evidence.scan('"42"'.strip('"')).evidence_bearing)
        self.assertFalse(evidence.scan("42").evidence_bearing)
        self.assertFalse(evidence.scan("true").evidence_bearing)
        self.assertTrue(evidence.scan('"published"').evidence_bearing)  # R2 unwraps the whole item once
        self.assertFalse(evidence.scan({"note": "42"}).evidence_bearing)
        self.assertFalse(evidence.scan({"note": '"published"'}).evidence_bearing)
        self.assertFalse(evidence.scan({"note": "x"}).evidence_bearing)
        self.assertFalse(evidence.scan(None).evidence_bearing)

    def test_nested_json_strings_are_scanned(self):
        inner = json.dumps(owner(X, 1))
        f = evidence.scan({"note": inner})
        self.assertIn(canon(X), f.identities)
        f = evidence.scan({"note": json.dumps([X])})
        self.assertIn(canon(X), f.identities)

    def test_escape_versus_literal_gives_tokens_only_through_the_raw_text(self):
        literal = "é" + "a" * 28
        raw = json.dumps(literal)  # '"\\u00e9aaaa..."'
        self.assertEqual(evidence.scan(literal).tokens, ())  # Path E: the decoded string
        self.assertTrue(evidence.scan(raw).tokens)  # Path R: the stored raw text holds "00e9" + 28 hex

    def test_scanner_never_serialises_a_path_e_value(self):
        item = {"owner": owner(X, 1), "note": "x"}
        real = json.dumps
        seen = []

        def spy(value, *args, **kwargs):
            seen.append(value)
            return real(value, *args, **kwargs)

        with mock.patch("json.dumps", side_effect=spy):
            evidence._run(item)
        self.assertTrue(seen)  # identities found are put in canonical form
        self.assertTrue(all(v is not item and v is not item["owner"] for v in seen))
        self.assertTrue(all(isinstance(v, list) and len(v) == 4 for v in seen))  # identity tuples only

    def test_resolution_key_places_publications(self):
        f = evidence.scan({"resolutions": {canon(X): [{"kind": "published", "message_id": 9}]}})
        self.assertIn((canon(X), 9), f.publications)
        self.assertFalse(f.unplaced)
        f = evidence.scan({"message_id": 9})
        self.assertTrue(f.unplaced)
        self.assertTrue(evidence.scan({"message_id": "9"}).bad_message)


class NestedScanningU107(unittest.TestCase):
    def nest(self, value, levels):
        for _ in range(levels):
            value = {"n": json.dumps(value)}
        return value

    def test_nested_evidence_at_levels_1_2_8(self):
        for levels in (1, 2, 8):
            f = evidence.scan(self.nest(list(X), levels))  # Path E: levels parses
            self.assertIn(canon(X), f.identities, levels)
            self.assertFalse(f.incomplete)

    def test_nine_levels_is_incomplete(self):
        f = evidence.scan(self.nest(list(X), 9))
        self.assertTrue(f.incomplete.startswith("NEST_MAX"))
        self.assertTrue(f.evidence_bearing)

    def test_failing_strings_are_ordinary_text(self):
        for s in ('{"a":1} x', "[1,2", "{bad}", "{bad " + X[3] + "}"):
            f = evidence.scan({"note": s})
            self.assertFalse(f.incomplete, s)
        self.assertIn(X[3], evidence.scan({"note": "{bad " + X[3] + "}"}).tokens)

    def test_string_of_a_string_leaves_an_uncovered_token(self):
        item = {"note": json.dumps(json.dumps(owner(X, 1)))}
        f = evidence.scan(item)
        self.assertIn(X[3], f.tokens)
        self.assertNotIn(canon(X), f.identities)

    def test_depth_limits_and_recursion_limit_independence(self):
        deep65 = "[" * 65 + "]" * 65
        deep5000 = "[" * 5000 + "]" * 5000
        results = []
        old = sys.getrecursionlimit()
        try:
            for limit in (old, 200):
                sys.setrecursionlimit(max(limit, 120))
                results.append((evidence._run({"n": deep65}), evidence._run({"n": deep5000}), evidence._run({"n": "[" * 60 + "]" * 60})))
        finally:
            sys.setrecursionlimit(old)
        for r65, r5000, r60 in results:
            self.assertTrue(r65.incomplete.startswith("DEPTH_MAX"))
            self.assertTrue(r5000.incomplete.startswith("DEPTH_MAX"))
            self.assertFalse(r60.incomplete)
        self.assertEqual(results[0], results[1])

    def test_scanning_is_read_only_and_repeatable(self):
        item = {"n": json.dumps({"m": json.dumps(owner(X, 1))})}
        before = (canon(item), digest(item))
        self.assertEqual(evidence._run(item), evidence._run(item))
        self.assertEqual((canon(item), digest(item)), before)

    def test_whole_item_limits_c47(self):
        with mock.patch.object(evidence, "NODES_MAX", 50):
            self.assertTrue(evidence._run(list(range(100))).incomplete.startswith("NODES_MAX"))
        with mock.patch.object(evidence, "PARSES_MAX", 2):
            self.assertTrue(evidence._run({"a": "[1]", "b": "[2]", "c": "[3]"}).incomplete.startswith("PARSES_MAX"))
        with mock.patch.object(evidence, "ITEM_CHARS_MAX", 10):
            self.assertTrue(evidence._run("x" * 11).incomplete.startswith("ITEM_CHARS_MAX"))
            self.assertTrue(evidence._run({"k": "x" * 11}).incomplete.startswith("ITEM_CHARS_MAX"))
        with mock.patch.object(evidence, "PARSED_CHARS_MAX", 5):
            self.assertTrue(evidence._run({"a": "[1, 2, 3]"}).incomplete.startswith("PARSED_CHARS_MAX"))

    def test_unexpected_failure_is_incomplete_never_evidence_free(self):
        with mock.patch.object(evidence._Scan, "walk", side_effect=MemoryError):
            f = evidence._run({"note": "x"})
        self.assertTrue(f.incomplete.startswith("unexpected failure"))
        self.assertTrue(f.evidence_bearing)

    def test_documentation_note_with_a_token_sample_blocks(self):
        item = {"note": "tokens look like " + "f" * 32}
        v = view_of(record(malformed=[item], acks=[ack(item)]))
        self.assertIn(k4m(item), v.analyses["x"].open)


class GatesU99U102(unittest.TestCase):
    def test_u99e_evidence_free_quarantine_items_are_acknowledgeable(self):
        for item in ("42", "null", '{"note": "x"}'):
            v = view_of(quarantine([item], [ack(item)]))
            self.assertEqual(v.quarantine_open, [], item)
            self.assertTrue(v.claimable("anything"))

    def test_u99_evidence_bearing_quarantine_item_refused_until_recovered_and_resolved(self):
        m = json.dumps(owner(X, 1, facts=[PUB(7)]))
        v = view_of(quarantine([m], [ack(m)]))
        self.assertEqual(v.quarantine_open, [k4m(m)])
        problems = evidence.quarantine_copy_problems(m, v.ctx)
        self.assertTrue(any("attributions" in p for p in problems))
        # Recovered (attribution + copy into A), but not yet resolved in A:
        v = view_of(quarantine([m], [ack(m)], [attr(X, "a")]), record("a", malformed=[m]))
        self.assertIn(k4m(m), v.quarantine_open)
        # Resolved in A with the publication; A's own copy acknowledged:
        a = record("a", malformed=[m], resolutions=res((X, RPUB(7))), acks=[ack(m)])
        v = view_of(quarantine([m], [ack(m)], [attr(X, "a")]), a)
        self.assertEqual(v.quarantine_open, [])
        self.assertEqual(v.analyses["a"].open, [])
        self.assertTrue(v.analyses["a"].published)  # A2: never claimable
        self.assertFalse(v.claimable("a"))
        self.assertTrue(v.claimable("other"))

    def test_u102_two_identities_two_lessons(self):
        m = json.dumps([owner(X, 1, facts=[PUB(7)]), owner(Y, 1)])
        base = [quarantine([m], [ack(m)], [attr(X, "a"), attr(Y, "b")])]
        a = record("a", malformed=[m], resolutions=res((X, RPUB(7))), acks=[ack(m)])
        b = record("b", malformed=[m], acks=[ack(m)])
        v = view_of(*base, a, b)
        self.assertEqual(v.analyses["a"].open, [])
        self.assertIn(k4m(m), v.analyses["b"].open)
        self.assertIn(k4m(m), v.quarantine_open)
        self.assertFalse(v.claimable("cc"))
        b = record("b", malformed=[m], acks=[ack(m)], resolutions=res((Y, RNOT)))
        v = view_of(*base, a, b)
        self.assertEqual(v.quarantine_open, [])
        self.assertTrue(v.claimable("b"))
        self.assertTrue(v.claimable("cc"))

    def test_u102b_misplaced_resolution_satisfies_nothing(self):
        m = json.dumps(owner(Y, 1))
        v = view_of(quarantine([m], [ack(m)], [attr(Y, "b")]), record("b", malformed=[m], acks=[ack(m)]),
                    record("a", resolutions=res((Y, RNOT))))
        self.assertIn(k4m(m), v.analyses["b"].open)
        self.assertIn(k4m(m), v.quarantine_open)

    def test_u102c_conflicting_attribution_invalidates_every_copy(self):
        m = json.dumps(owner(Y, 1))
        b = record("b", malformed=[m], acks=[ack(m)], resolutions=res((Y, RNOT)))
        ok = view_of(quarantine([m], [ack(m)], [attr(Y, "b")]), b)
        self.assertEqual(ok.quarantine_open, [])
        bad = view_of(quarantine([m], [ack(m)], [attr(Y, "b"), attr(Y, "cc")]), b)
        self.assertIn(k4m(m), bad.quarantine_open)
        self.assertIn(k4m(m), bad.analyses["b"].open)

    def test_x6_claims_make_an_identity_conflicted(self):
        m = json.dumps(owner(Y, 1))
        claim = json.dumps({"identity": Y, "lesson_id": "zz"})
        b = record("b", malformed=[m], acks=[ack(m)], resolutions=res((Y, RNOT)))
        v = view_of(quarantine([m, claim], [ack(m)], [attr(Y, "b")]), b)
        self.assertIn(k4m(m), v.analyses["b"].open)

    def test_u102e_unrecoverable_items(self):
        token_only = json.dumps({"reason": "lost " + X[3]})
        unplaced = json.dumps({"message_id": 5, "token": X[3]})
        two = json.dumps([owner(X, 1), owner(ident(5, run="77"), 1)])
        for m in (token_only, unplaced, two):
            v = view_of(quarantine([m], [ack(m)], [attr(X, "a")]), record("a", malformed=[m], acks=[ack(m)], resolutions=res((X, RNOT))))
            self.assertIn(k4m(m), v.quarantine_open, m)

    def test_u102f_record_scope(self):
        m = json.dumps(owner(X, 1))
        v = view_of(quarantine([m], [ack(m)], [attr(X, "a")]), record("a", malformed=[m], resolutions=res((X, RNOT))))
        self.assertIn(k4m(m), v.analyses["a"].open)  # the quarantine ack never clears A's copy

    def test_x7b_item_held_outside_its_lessons(self):
        m = json.dumps(owner(X, 1))
        a = record("a", malformed=[m], acks=[ack(m)], resolutions=res((X, RNOT)))
        d = record("d", malformed=[m])
        v = view_of(quarantine([m], [ack(m)], [attr(X, "a")]), a, d)
        self.assertIn(k4m(m), v.analyses["a"].open)
        self.assertIn(k4m(m), v.quarantine_open)

    def test_u102h_stored_attributions_survive_slot_trimming(self):
        m = json.dumps(owner(X, 1))
        a = record("a", malformed=[m], acks=[ack(m)], resolutions=res((X, RNOT)))
        slots = [{"slot_id": f"2027-01-01-1000-IST+{i:03d}", "date": "2027-01-01", "slot": "am", "status": "failed"} for i in range(450)]
        before = view_of(quarantine([m], [ack(m)], [attr(X, "a")]), a, *slots)
        records = ledgerdoc.doc_records(before.doc)
        after = ledgerdoc.view(ledgerdoc.doc_from_records(records))
        self.assertEqual(before.quarantine_open, after.quarantine_open)
        self.assertEqual(after.quarantine_open, [])


class FindingsDeterminismU108(unittest.TestCase):
    def test_field_order_and_save_cycles(self):
        e1 = owner(X, 1, facts=[PUB(7)])
        e2 = dict(reversed(list(e1.items())))
        self.assertEqual(evidence._run(e1), evidence._run(e2))
        raw = '{"slot_id": "lesson:x", "kind": "lesson_claim", "lesson_id": "x", "owner": ' + json.dumps(e1) + ', "owner": null}'
        doc = ledgerdoc.parse_doc(f"[{raw}]")
        f1 = evidence.scan(next(iter(doc.lessons["x"].malformed.values())))
        for _ in range(3):
            doc = ledgerdoc.parse_doc(ledgerdoc.dumps(ledgerdoc.doc_records(doc)))
        f2 = evidence.scan(next(iter(doc.lessons["x"].malformed.values())))
        self.assertEqual(f1, f2)


if __name__ == "__main__":
    unittest.main()
