"""Lesson claim records: per-copy check, B.2 merge, conflict keys, acknowledgements (P1.2a Part B, C-19 to C-31)."""
import json
import random
import unittest

from autopost import ledgerdoc, lessonrec, statefiles
from autopost.ledgerio import canon, digest
from tests.lessonfix import (
    PUB, REL, RCONF, RNOT, RPUB, TOKENS, all_orders, analysis, ident, k4m, key_text, lesson_bytes, merge_texts, owner,
    record, res, sup, text, view_of,
)

A, B, C, D = ident(1), ident(2), ident(3), ident(4)


def keys_of(a, kind):
    return sorted(t for t in a.open if json.loads(t)[0] == kind)


class MergeU1toU14(unittest.TestCase):
    def same_everywhere(self, *elements_per_copy):
        texts = [text(*e) for e in elements_per_copy]
        results = {lesson_bytes(t) for t in all_orders(texts)}
        self.assertEqual(len(results), 1)
        return merge_texts(*texts)

    def test_u1_same_message_same_owner(self):
        merged = self.same_everywhere([record(owners=[owner(A, facts=[PUB(7)])])], [record(owners=[owner(A, facts=[PUB(7)])])])
        a = analysis(*json.loads(merged))
        self.assertEqual((a.state, a.message_id, a.open), ("published", 7, []))

    def test_u2_same_message_two_owners(self):
        merged = self.same_everywhere(
            [record(owners=[owner(A, 1, facts=[PUB(7)])])], [record(owners=[owner(B, 2, sup(( A, 1)), facts=[PUB(7)])])]
        )
        a = analysis(*json.loads(merged))
        self.assertEqual((a.state, a.message_id), ("published", 7))
        self.assertEqual(keys_of(a, "K1"), [])
        self.assertEqual(keys_of(a, "K2"), [])

    def test_u3_two_messages_open_k1_and_block(self):
        merged = self.same_everywhere([record(owners=[owner(A, facts=[PUB(7)])])], [record(owners=[owner(B, 2, sup((A, 1)), facts=[PUB(8)])])])
        v = view_of(*json.loads(merged))
        a = v.analyses["x"]
        self.assertEqual(a.message_id, None)
        self.assertIn(key_text("K1", lessonrec.pair([A, 7], [B, 8])), a.open)
        self.assertFalse(v.claimable("x"))

    def test_u4_published_vs_stale_copy(self):
        a = analysis(json.loads(self.same_everywhere([record(owners=[owner(A, facts=[PUB(7)])])], [record(owners=[owner(A)])]))[0])
        self.assertEqual((a.state, a.open), ("published", []))
        a = analysis(json.loads(self.same_everywhere([record(owners=[owner(A, facts=[PUB(7)])])], [record(owners=[owner(A, facts=[REL])])]))[0])
        self.assertEqual(a.state, "published")
        self.assertIn(key_text("K4c", A, lessonrec.pair(["pub", 7], ["rel"])), a.open)

    def test_u5_to_u10_same_seq_owners_open_k2(self):
        for fa, fb in (([PUB(7)], [REL]), ([], [REL]), ([], []), ([REL], [REL])):
            a = analysis(json.loads(self.same_everywhere([record(owners=[owner(A, facts=fa)])], [record(owners=[owner(B, facts=fb)])]))[0])
            self.assertIn(key_text("K2", 1, lessonrec.pair(A, B)), a.open)
            self.assertEqual(len(a.keys) >= 1, True)

    def test_u6_published_vs_later_claim_opens_k3d(self):
        a = analysis(record(owners=[owner(A, facts=[PUB(7)]), owner(B, 2, sup((A, 1)))]))
        self.assertTrue(keys_of(a, "K3d"))
        self.assertEqual(a.state, "published")

    def test_u12_nested_partial_copies_all_orders_identical_and_flattened(self):
        a_rel = owner(A, 1, facts=[REL])
        b_rel = owner(B, 2, sup((A, 1)), facts=[REL])
        c_pub = owner(C, 3, sup((B, 2)), facts=[PUB(9)])
        copies = [
            [record(owners=[a_rel])],
            [record(owners=[dict(b_rel, previous=[a_rel])])],
            [record(owners=[dict(c_pub, previous=[dict(b_rel, previous=[a_rel])])])],
        ]
        merged = self.same_everywhere(*copies)
        rec = json.loads(merged)[0]
        self.assertEqual(len([rec["owner"]] + rec["previous"]), 3)
        self.assertEqual(merge_texts(merged, merged), merged)  # x + x = x
        a = analysis(rec)
        self.assertEqual((a.state, a.message_id, a.open), ("published", 9, []))

    def test_u13_published_input_is_never_claimed_or_released(self):
        rng = random.Random(13)
        for _ in range(200):
            facts = [rng.choice([[], [REL], [PUB(5)]]) for _ in range(2)]
            facts[rng.randrange(2)] = [PUB(5)]
            a = analysis(record(owners=[owner(A, facts=facts[0]), owner(B, 2, sup((A, 1)), facts=facts[1])]))
            self.assertEqual(a.state, "published")


class K5AndSeqU15toU24(unittest.TestCase):
    def test_u15_two_live_owners_at_different_seq(self):
        v = view_of(record(owners=[owner(A, 1), owner(B, 2, [])]))
        a = v.analyses["x"]
        self.assertTrue(a.k5)
        self.assertIsNone(a.owner)
        self.assertTrue(keys_of(a, "K3a"))
        self.assertFalse(v.claimable("x"))

    def test_u16_three_live_owners_identical_in_every_order(self):
        texts = [text(record(owners=[owner(A, 1)])), text(record(owners=[owner(B, 2, sup((A, 1)))])), text(record(owners=[owner(C, 3, sup((B, 2)))]))]
        self.assertEqual(len({lesson_bytes(t) for t in all_orders(texts)}), 1)
        a = analysis(*json.loads(merge_texts(*texts)))
        self.assertTrue(a.k5)
        self.assertIsNone(a.owner)

    def test_u17_named_predecessor_without_its_release_gets_an_integrity_fact(self):
        a = analysis(record(owners=[owner(A, 1), owner(B, 2, sup((A, 1)))]))
        self.assertIn(key_text("K4i", B, A), a.open)
        self.assertTrue(a.k5)

    def test_u18_bot_release_ends_k5_but_keys_stay(self):
        rec1 = record(owners=[owner(A, 1), owner(B, 2, [])])
        rec2 = record(owners=[owner(A, 1, facts=[REL])])
        a = analysis(*json.loads(merge_texts(text(rec1), text(rec2))))
        self.assertFalse(a.k5)
        self.assertTrue(keys_of(a, "K3a"))
        self.assertTrue(a.open)

    def test_u21_one_identity_two_seq_values(self):
        texts = [text(record(owners=[owner(A, 1)])), text(record(owners=[owner(A, 2)])), text(record(owners=[owner(A, 1)]))]
        merged = merge_texts(*texts)
        rec = json.loads(merged)[0]
        self.assertIsNone(rec["owner"])
        entry = rec["previous"][0]
        self.assertIsNone(entry["seq"])
        self.assertEqual(entry["fixed_values"]["seq"], [1, 2])
        a = analysis(rec)
        self.assertTrue(keys_of(a, "K4f"))
        self.assertEqual(len({lesson_bytes(t) for t in all_orders(texts)}), 1)

    def test_u22_reordered_supersedes_is_one_value(self):
        p, q = ident(5), ident(6)
        v1 = sup((p, 1), (q, 1))
        v2 = list(reversed(v1))
        base = [owner(p, 1, facts=[REL]), owner(q, 1, facts=[REL])]
        merged = merge_texts(text(record(owners=base + [owner(B, 2, v1)])), text(record(owners=base + [owner(B, 2, v2)])))
        a = analysis(*json.loads(merged))
        self.assertEqual([t for t in a.keys if json.loads(t)[0] == "K4f"], [])

    def test_u24_clearing_k4_needs_resolution_then_ack(self):
        base = [owner(A, 1, facts=[REL]), owner(A, 2, facts=[REL])]
        merged = merge_texts(text(record(owners=base[:1])), text(record(owners=base[1:])))
        a = analysis(*json.loads(merged))
        k4f = keys_of(a, "K4f")[0]
        rec = json.loads(merged)[0]
        rec["acks"] = [{"key": json.loads(k4f)}]
        self.assertIn(k4f, analysis(rec).open)  # not resolved yet
        rec["resolutions"] = res((A, RNOT))
        self.assertNotIn(k4f, analysis(rec).open)


class AcksSchemaU78U79(unittest.TestCase):
    H = "a" * 64
    VALID = [
        {"key": ["K1", lessonrec.pair([A, 1], [B, 2])], "primary": 1},
        {"key": ["K2", 1, lessonrec.pair(A, B)]},
        {"key": ["K3a", A, 2, H]},
        {"key": ["K3b", A, 3, H, H, "entry", 1]},
        {"key": ["K3c", A, H, H]},
        {"key": ["K3d", A, H, H, 4]},
        {"key": ["K3e", A, 2, H, B]},
        {"key": ["K4f", A, "seq", sorted([H, "b" * 64])]},
        {"key": ["K4c", A, lessonrec.pair(["pub", 1], ["rel"])]},
        {"key": ["K4i", A, B]},
        {"key": ["K4m", H]},
        {"key": ["K6", lessonrec.pair(A, ident(2, token=A[3]))]},
        {"key": ["K7", A, ["K3a", B, 2, H]]},
    ]

    def test_u78_each_kind_valid(self):
        for entry in self.VALID:
            self.assertTrue(lessonrec.valid_ack(entry), entry)

    def test_u78_mutations_are_malformed(self):
        bad = [
            {"key": ["K2", 1, lessonrec.pair(A, B), 9]},
            {"key": ["K2", True, lessonrec.pair(A, B)]},
            {"key": ["K2", 1.0, lessonrec.pair(A, B)]},
            {"key": ["K2", "1", lessonrec.pair(A, B)]},
            {"key": ["K2", 0, lessonrec.pair(A, B)]},
            {"key": ["K2", 1, [B, A] if canon(B) > canon(A) else [A, B]]},  # wrong order
            {"key": ["K2", 1, [A, A]]},
            {"key": ["K3e", A, 1, self.H, B]},
            {"key": ["K3b", A, 3, self.H, self.H, "entry", 2]},
            {"key": ["K3a", A, 2, "A" * 64]},
            {"key": ["K3a", A, 2, "a" * 63]},
            {"key": ["K4f", A, "token", sorted([self.H, "b" * 64])]},
            {"key": ["K3b", A, 3, self.H, self.H, "other", 1]},
            {"key": ["K6", lessonrec.pair(A, B)]},
            {"key": ["K1", lessonrec.pair([A, 1], [B, 1])], "primary": 1},
            {"key": ["K4c", A, lessonrec.pair(["rel"], ["notpub"])]},
            {"key": ["K7", A, ["K7", A, ["K3a", B, 2, self.H]]]},
            {"key": ["K7", A, ["K2", 1, lessonrec.pair(A, B)]]},
            {"key": ["K9", A]},
            {"key": ["K1p", [1, 2]]},
            {"key": "K5:[a,b]"},
            {"key": ["K4m", self.H], "note": "x"},
            {"key": [["x"], 1, 2, "1" * 32], "primary": 1},
            {"key": ["K2", 1, lessonrec.pair(["bad id", "1", 1, TOKENS[0]], B)]},
        ]
        for entry in bad:
            self.assertFalse(lessonrec.valid_ack(entry), entry)

    def test_u79_primary_rules(self):
        k1 = ["K1", lessonrec.pair([A, 1], [B, 2])]
        for entry in ({"key": k1}, {"key": k1, "primary": 0}, {"key": k1, "primary": "5"}, {"key": k1, "primary": True},
                      {"key": ["K2", 1, lessonrec.pair(A, B)], "primary": 1}, {"key": ["K4m", self.H], "primary": 1}):
            self.assertFalse(lessonrec.valid_ack(entry), entry)
        self.assertTrue(lessonrec.valid_ack({"key": k1, "primary": 99}))  # outside the pair: schema-valid

    def test_malformed_ack_goes_to_malformed_and_opens_k4m(self):
        bad = {"key": ["K2", 0, lessonrec.pair(A, B)]}
        a = analysis(record(acks=[bad]))
        self.assertIn(k4m(bad), a.open)


class K1PrimaryU60U64U80(unittest.TestCase):
    def published_pair(self, extra_res=(), acks=()):
        return record(
            owners=[owner(A, 1, facts=[PUB(1)]), owner(B, 2, sup((A, 1)), facts=[PUB(2)])],
            resolutions=res((A, RPUB(1)), (B, RPUB(2)), *extra_res), acks=list(acks),
        )

    def test_ack_needs_primary_with_manual_publication(self):
        k1 = ["K1", lessonrec.pair([A, 1], [B, 2])]
        a = analysis(self.published_pair(acks=[{"key": k1, "primary": 1}]))
        self.assertNotIn(canon(k1), a.open)
        self.assertEqual(a.message_id, 1)
        a = analysis(self.published_pair(acks=[{"key": k1, "primary": 7}]))
        self.assertIn(canon(k1), a.open)  # 7 has no manual publication

    def test_u80_k1p_only_from_valid_acks(self):
        k1 = ["K1", lessonrec.pair([A, 1], [B, 2])]
        fabricated = {"key": ["K1", lessonrec.pair([A, 1], [C, 9])], "primary": 9}
        a = analysis(self.published_pair(acks=[{"key": k1, "primary": 1}, fabricated]))
        self.assertEqual((a.k1p, a.message_id), ([], 1))
        unconfirmed = {"key": k1, "primary": 2}
        rec = self.published_pair(acks=[{"key": k1, "primary": 1}, unconfirmed])
        a = analysis(rec)
        self.assertTrue(a.k1p)  # 2 is confirmed (B has a manual published(2)), so both acks are valid
        self.assertIsNone(a.message_id)


class AckGateB6(unittest.TestCase):
    def test_u11_ack_refused_while_live_or_only_bot_released(self):
        k2 = ["K2", 1, lessonrec.pair(A, B)]
        for fa in ([], [REL]):
            a = analysis(record(owners=[owner(A, facts=fa), owner(B, facts=[REL])], acks=[{"key": k2}]))
            self.assertIn(canon(k2), a.open)
        a = analysis(record(owners=[owner(A), owner(B, facts=[REL])], acks=[{"key": k2}], resolutions=res((A, RNOT), (B, RCONF))))
        self.assertNotIn(canon(k2), a.open)

    def test_x4_record_scope(self):
        item = {"note": "x"}
        k = k4m(item)
        v = view_of(record("x", malformed=[item]), record("y", acks=[{"key": json.loads(k)}]))
        self.assertIn(k, v.analyses["x"].open)
        v = view_of(record("x", malformed=[item], acks=[{"key": json.loads(k)}]))
        self.assertNotIn(k, v.analyses["x"].open)


class TheoremChecks(unittest.TestCase):
    def test_k5_implies_open_key_with_live_owner_in_ids(self):
        rng = random.Random(4)
        ids = [A, B, C]
        for _ in range(400):
            owners = []
            for n, i in enumerate(ids):
                if rng.random() < 0.8:
                    s = rng.randint(1, 3)
                    prev = rng.sample([j for j in ids if j != i], rng.randint(0, 2))
                    owners.append(owner(i, s, sup(*[(j, rng.randint(1, 3), rng.choice(["released", "claimed"])) for j in prev]),
                                        facts=rng.choice([[], [], [REL], [PUB(5 + n)]])))
            if not owners:
                continue
            a = analysis(record(owners=owners))
            if a.k5:
                live = set(a.live)
                self.assertTrue(any(live & set(a.keys[t].ids) for t in a.open if t in a.keys), owners)
                self.assertIsNone(a.owner)

    def test_u19_no_bot_fact_alone_makes_a_conflict_claimable(self):
        rec = record(owners=[owner(A, 1), owner(B, 1)])
        rec2 = record(owners=[owner(A, 1, facts=[REL]), owner(B, 1, facts=[REL])])
        v = view_of(*json.loads(merge_texts(text(rec), text(rec2))))
        self.assertFalse(v.claimable("x"))


class IntegrityAndDuplicateTokens(unittest.TestCase):
    def test_u33_same_faulty_copy_gives_one_fact(self):
        faulty = text(record(owners=[owner(A, 1), owner(B, 2, sup((A, 1)))]))
        once = merge_texts(faulty)
        twice = merge_texts(faulty, faulty, once)
        self.assertEqual(lesson_bytes(once), lesson_bytes(twice))
        entry = next(e for e in [json.loads(once)[0]["owner"] or {}] + json.loads(once)[0]["previous"] if e.get("token") == B[3])
        self.assertEqual(len([f for f in entry["facts"] if f["kind"] == "integrity_error"]), 1)

    def test_u41_shared_token_opens_k6(self):
        o1 = ident(1, slot="2027-01-05-1000-IST", run="1")
        o2 = ident(1, slot="2027-01-06-1000-IST", run="2")
        a = analysis(record(owners=[owner(o1, 1, facts=[REL]), owner(o2, 2, sup((o1, 1)))]))
        self.assertIn(key_text("K6", lessonrec.pair(o1, o2)), a.open)
        self.assertIsNone(a.owner)

    def test_u42_facts_never_mixed_between_identities(self):
        o1 = ident(1, run="1")
        o2 = ident(1, run="2")
        a = analysis(record(owners=[owner(o1, 1, facts=[PUB(4)]), owner(o2, 1, facts=[REL])]))
        self.assertEqual(keys_of(a, "K1"), [])
        self.assertEqual(a.state, "published")
        self.assertTrue(keys_of(a, "K6"))


class SupersedesShapes(unittest.TestCase):
    def test_u29_wrong_shapes(self):
        a = analysis(record(owners=[owner(A, 1, facts=[REL]), owner(B, 3, sup((A, 1)))]))
        self.assertTrue(keys_of(a, "K3b"))
        a = analysis(record(owners=[owner(A, 1, facts=[REL]), owner(B, 2, sup((A, 5)))]))
        self.assertTrue(keys_of(a, "K3b"))

    def test_u29_malformed_owners_open_k4m(self):
        for bad in (owner(A, 1, token="xyz"), owner(A, "3"), owner(A, 0), owner(A, 1, facts=[{"kind": "published", "by": "bot", "message_id": 0}]),
                    owner(A, 1, extra_field=1), owner(A, 1, facts=[{"kind": "acknowledged", "key": []}])):
            if "token" in bad and bad["token"] == "xyz":
                pass
            a = analysis(record(owners=[bad]))
            self.assertEqual(len(keys_of(a, "K4m")), 1, bad)
            self.assertEqual(a.live, [])

    def test_ack_under_resolutions_is_malformed(self):
        a = analysis(record(resolutions={canon(A): [{"key": ["K4m", "a" * 64]}]}))
        self.assertEqual(len(keys_of(a, "K4m")), 1)

    def test_u35_unnamed_predecessor_k3e(self):
        p, x = ident(5), ident(6)
        a = analysis(record(owners=[owner(p, 1, facts=[REL]), owner(x, 1, facts=[REL]), owner(B, 2, sup((p, 1)))]))
        self.assertTrue(keys_of(a, "K3e"))
        self.assertTrue(keys_of(a, "K2"))

    def test_u39_order_only_difference_is_one_value(self):
        p, x = ident(5), ident(6)
        base = [owner(p, 1, facts=[REL]), owner(x, 1, facts=[REL])]
        t1 = text(record(owners=base + [owner(B, 2, sup((p, 1), (x, 1)))]))
        t2 = text(record(owners=base + [owner(B, 2, sup((x, 1), (p, 1)))]))
        a = analysis(*json.loads(merge_texts(t1, t2)))
        self.assertEqual(keys_of(a, "K4f"), [])
        self.assertEqual(keys_of(a, "K3e"), [])

    def test_k7_descendant_fault(self):
        p3 = ident(5)
        a = analysis(record(owners=[owner(A, 1), owner(p3, 3, [], facts=[REL]), owner(B, 4, sup((p3, 3)))]))
        self.assertTrue(any(json.loads(t)[0] == "K7" and json.loads(t)[1] == B for t in a.open))


class CollectionsC31(unittest.TestCase):
    def test_u89_list_and_field_orders_do_not_matter(self):
        o = owner(A, 1, facts=[REL, PUB(3)])
        o2 = dict(reversed(list(owner(A, 1, facts=[PUB(3), REL]).items())))
        t1 = text(record(owners=[o, owner(B, 2, sup((A, 1)))], alerted=["b", "a"], malformed=[{"q": 1, "p": 2}], updated_at="t"))
        t2 = text(record(owners=[owner(B, 2, sup((A, 1))), o2], alerted=["a", "b", "a"], malformed=[{"p": 2, "q": 1}], updated_at="t"))
        self.assertEqual(lesson_bytes(merge_texts(t1)), lesson_bytes(merge_texts(t2)))
        rec = json.loads(merge_texts(t1))[0]
        self.assertIn({"field": "updated_at", "value": "t"}, rec["malformed"])
        self.assertEqual(rec["alerted"], ["a", "b"])

    def test_field_alone_equals_one_element_fixed_values(self):
        t1 = text(record(owners=[owner(A, 1)]))
        t2 = text(record(owners=[owner(A, 1, fixed_values={"seq": [1]})]))
        self.assertEqual(lesson_bytes(merge_texts(t1)), lesson_bytes(merge_texts(t2)))

    def test_null_with_one_fixed_value_is_malformed(self):
        a = analysis(record(owners=[owner(A, None, fixed_values={"seq": [1]})]))
        self.assertEqual(len(keys_of(a, "K4m")), 1)

    def test_u84_fixed_values_atoms(self):
        for bad in ([0, 1], [-1, 2], [True, 2], [1.5, 2], ["2", 3]):
            a = analysis(record(owners=[owner(A, None, fixed_values={"seq": bad})]))
            self.assertEqual(len(keys_of(a, "K4m")), 1, bad)
        a = analysis(record(owners=[owner(A, None, fixed_values={"seq": [1, 2]})]))
        self.assertTrue(keys_of(a, "K4f"))

    def test_u82_acks_bytes_deterministic(self):
        k1 = {"primary": 1, "key": ["K1", lessonrec.pair([A, 1], [B, 2])]}
        k2 = {"key": ["K2", 1, lessonrec.pair(A, B)]}
        km = {"key": ["K4m", "a" * 64]}
        texts = [text(record(acks=[k1, k2, km])), text(record(acks=[km, k2, k1, km])), text(record(acks=[k2, km, k1]))]
        out = {statefiles.merged_text(statefiles.LEDGER_FILE, t, t) for t in texts}
        self.assertEqual(len({lesson_bytes(o) for o in out}), 1)
        rec = json.loads(out.pop())[0]
        self.assertEqual(rec["acks"], sorted(rec["acks"], key=canon))
        self.assertEqual(list(rec["acks"][0]), ["key", "primary"] if "primary" in rec["acks"][0] else ["key"])


class MergeLawsU90(unittest.TestCase):
    def random_copy(self, rng):
        ids = [A, B, C, ident(1, run="9")]
        owners = []
        for i in rng.sample(ids, rng.randint(0, 3)):
            owners.append(owner(
                i, rng.choice([1, 2, 3]), rng.choice([[], sup((A, 1)), sup((B, 2), (A, 1)), sup((C, 2, "claimed"))]),
                facts=rng.sample([REL, PUB(rng.randint(1, 3))], rng.randint(0, 1)),
                claimed_at=rng.choice(["t1", "t2"]),
            ))
        r = rng.random()
        return record(
            owners=owners, resolutions=res(*([(rng.choice(ids), rng.choice([RNOT, RPUB(1)]))] if r < 0.3 else [])),
            acks=[{"key": ["K2", 1, lessonrec.pair(A, B)]}] if r > 0.7 else [], malformed=rng.choice([[], [7], [{"n": 1}]]),
            alerted=rng.sample(["k1", "k2"], rng.randint(0, 2)),
        )

    def test_u90_laws_on_random_copies(self):
        rng = random.Random(90)
        n = 0
        for _ in range(6667):  # 3 copies each: 20,001 random copies (U90)
            a, b, c = (text(self.random_copy(rng)) for _ in range(3))
            ab, ba = merge_texts(a, b), merge_texts(b, a)
            self.assertEqual(lesson_bytes(ab), lesson_bytes(ba))
            self.assertEqual(lesson_bytes(merge_texts(ab, c)), lesson_bytes(merge_texts(a, merge_texts(b, c))))
            self.assertEqual(lesson_bytes(merge_texts(a, a)), lesson_bytes(merge_texts(a)))
            na = merge_texts(a)
            self.assertEqual(lesson_bytes(merge_texts(na)), lesson_bytes(na))
            n += 1
        self.assertEqual(n, 6667)


class PartitionC32toC36(unittest.TestCase):
    def slots(self, n, start=0):
        return [{"slot_id": f"2026-{1 + (i // 28) % 12:02d}-{1 + i % 28:02d}-1000-IST-{i:04d}", "date": "2026-01-01", "slot": "am",
                 "status": "published", "updated_at": "t"} for i in range(start, start + n)]

    def test_u91_several_records_per_input_and_non_objects(self):
        t1 = text(record(owners=[owner(A, 1, facts=[REL])]), record(owners=[owner(B, 2, sup((A, 1)))]))
        t2 = text(record(alerted=["z"]), 42)
        out = [lesson_bytes(o) for o in all_orders([t1, t2])]
        self.assertEqual(len(set(out)), 1)
        merged = json.loads(merge_texts(t1, t2))
        self.assertEqual(len([r for r in merged if isinstance(r, dict) and r.get("slot_id") == "lesson:x"]), 1)
        q = merged[-1]
        self.assertEqual((q["slot_id"], q["malformed"]), ("lesson-quarantine", ["42"]))

    def test_u92_trimming_counts_slot_records_only(self):
        lessons = [record(f"l{i:02d}") for i in range(74)]
        elements = lessons + self.slots(420) + [{"slot_id": "lesson-quarantine", "kind": "lesson_quarantine", "malformed": [], "acks": [], "attributions": []}]
        merged = json.loads(statefiles.merged_text(statefiles.LEDGER_FILE, text(*elements), "[]"))
        slot_part = [r for r in merged if not str(r.get("slot_id")).startswith("lesson")]
        self.assertEqual(len(slot_part), 400)
        self.assertEqual(slot_part[-1]["slot_id"], self.slots(420)[-1]["slot_id"] if False else max(r["slot_id"] for r in self.slots(420)))
        self.assertEqual(len([r for r in merged if str(r.get("slot_id")).startswith("lesson:")]), 74)
        self.assertEqual(merged[-1]["slot_id"], "lesson-quarantine")

    def test_unresolved_publishing_slot_is_never_trimmed(self):
        old = {"slot_id": "2000-01-01-1000-IST", "date": "2000-01-01", "slot": "am", "status": "publishing", "updated_at": "t"}
        merged = json.loads(statefiles.merged_text(statefiles.LEDGER_FILE, text(old, *self.slots(420)), "[]"))
        self.assertIn(old["slot_id"], [r["slot_id"] for r in merged])

    def test_u96_association_rows(self):
        cases = {
            "quarantine": [42, "x", [], None, True, {"kind": "lesson_claim"}, {"slot_id": "lesson:"}, {"slot_id": "lesson:bad id"},
                           {"slot_id": 5}, {"slot_id": "lesson-quarantine", "x": 1}, {"kind": "lesson_quarantine", "slot_id": "s"}],
        }
        for element in cases["quarantine"]:
            v = view_of(element)
            self.assertTrue(v.quarantine_open, element)
            self.assertFalse(v.claimable("anything"))
        v = view_of({"slot_id": "lesson-foo", "status": "published"})
        self.assertEqual(v.doc.slots[0]["slot_id"], "lesson-foo")
        self.assertTrue(v.claimable("foo"))


class DuplicateKeysU94U95U100(unittest.TestCase):
    def test_u94_top_level_duplicates_keep_exact_bytes(self):
        raw = '{"slot_id": "lesson:x", "kind": "lesson_claim", "lesson_id": "x", "seq": 1, "seq": 2}'
        doc = ledgerdoc.parse_doc(f"[{raw}]".encode())
        rec = doc.lessons["x"]
        self.assertEqual(list(rec.malformed.values()), [raw])
        v = ledgerdoc.view(doc)
        self.assertIn(k4m(raw), v.analyses["x"].open)
        raw2 = '{"slot_id":"lesson:x","slot_id":"lesson:x","kind":"lesson_claim"}'
        self.assertEqual(list(ledgerdoc.parse_doc(f"[{raw2}]").lessons["x"].malformed.values()), [raw2])

    def test_u95_nested_duplicates_contribute_nothing(self):
        o = json.dumps(owner(A, 1, facts=[PUB(4)]))
        nested = o.replace('"seq": 1', '"seq": 1, "seq": 1')
        raw = '{"slot_id": "lesson:x", "kind": "lesson_claim", "lesson_id": "x", "owner": ' + nested + "}"
        v = ledgerdoc.view(ledgerdoc.parse_doc(f"[{raw}]"))
        a = v.analyses["x"]
        self.assertEqual(a.state, "released")  # the published fact inside does not publish
        self.assertEqual(a.live, [])
        self.assertEqual(keys_of(a, "K4m"), [k4m(raw)])

    def test_slot_record_with_duplicate_behaves_as_before(self):
        doc = ledgerdoc.parse_doc('[{"slot_id": "s", "status": "failed", "status": "published"}]')
        self.assertEqual(doc.slots, [{"slot_id": "s", "status": "published"}])

    def test_u100_object_pairs_and_to_plain(self):
        from autopost.ledgerio import ObjectPairs, elements, has_duplicate, to_plain

        vals = elements('[{"a":1},{"a":1,"a":2},{"x":[{"b":[{"c":1,"c":1}]}]},[[1],[2]]]')
        self.assertFalse(has_duplicate(vals[0][0]))
        self.assertTrue(has_duplicate(vals[1][0]))
        self.assertTrue(has_duplicate(vals[2][0]))
        self.assertIsInstance(vals[3][0], list)
        self.assertIsInstance(vals[0][0], ObjectPairs)
        rng = random.Random(100)
        for _ in range(5000):
            rec = {"slot_id": f"s{rng.randint(0, 99)}", "n": [rng.randint(0, 9) for _ in range(rng.randint(0, 3))], "d": {"k": rng.random()}}
            src = json.dumps(rec)
            (value, raw), = elements(f"[{src}]")
            self.assertEqual(to_plain(value), json.loads(src))
            self.assertEqual(raw, src)


class BytesAndSurrogatesU101U104(unittest.TestCase):
    def test_bom_and_invalid_utf8_fail_closed(self):
        with self.assertRaises(ValueError):
            ledgerdoc.parse_doc(b"\xef\xbb\xbf[]")
        with self.assertRaises(ValueError):
            ledgerdoc.parse_doc(b'[{"slot_id": "\xff"}]')

    def test_raw_text_is_byte_exact(self):
        raw = '{"slot_id": "lesson:x",\r\n\t"kind": "lesson_claim",  "lesson_id": "x", "n": "\\u00e9 é 😀", "n": 1}'
        data = f"[\n  {raw}\n]\n".encode("utf-8")
        doc = ledgerdoc.parse_doc(data)
        (m,) = doc.lessons["x"].malformed.values()
        self.assertEqual(m.encode("utf-8"), raw.encode("utf-8"))
        out = ledgerdoc.dumps(ledgerdoc.doc_records(doc))
        for _ in range(3):
            doc = ledgerdoc.parse_doc(out.encode("utf-8"))
            out = ledgerdoc.dumps(ledgerdoc.doc_records(doc))
        (m2,) = doc.lessons["x"].malformed.values()
        self.assertEqual(digest(m2), digest(m))
        self.assertNotIn("\r", out.replace("\\r", ""))

    def test_a3_lone_surrogates(self):
        raw = '{"slot_id": "lesson:x", "kind": "lesson_claim", "lesson_id": "x", "malformed": [{"a": {"b": {"\\ud800": "\\udc00x"}}}]}'
        doc = ledgerdoc.parse_doc(f"[{raw}]")
        self.assertEqual(list(doc.lessons["x"].malformed.values()), [raw])
        out = ledgerdoc.dumps(ledgerdoc.doc_records(doc))
        out.encode("utf-8")  # writable

    def test_a2_resolution_only_publication(self):
        a = analysis(record(resolutions=res((A, RPUB(5)))))
        self.assertEqual((a.state, a.message_id), ("published", 5))
        a = analysis(record(owners=[owner(B, 1, facts=[PUB(6)])], resolutions=res((A, RPUB(5)))))
        self.assertTrue(keys_of(a, "K1"))
        a = analysis(record(resolutions=res((A, RPUB(5)), (A, RNOT))))
        self.assertTrue(keys_of(a, "K4c"))


if __name__ == "__main__":
    unittest.main()
