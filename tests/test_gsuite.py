"""G1-G15 against real git (spec digest 1, S8; G8 is in tests/test_conflictalerts.py).

Each scenario starts from a fresh bare repository. Every copy of the lesson's claim record is written into its own
real clone, made from the same tip, and the workflow's save script (run with bash) pushes them in every order (all 6
orders for three clones). The resulting ledger.json must be byte-identical in every order and must equal the pure
merge of the same copies. Then a real run for the lesson is refused with 0 sends and one alert, and where the spec
says so the conflict is cleared with --resolve-lesson from a laptop clone.
"""
import itertools
import json
import os
import unittest

import main
from autopost import ledgerdoc, resolve
from autopost import ledger as L
from autopost.ledgerio import canon
from tests.lessonfix import REL, TOKENS, ident, owner, record, sup
from tests.test_checkpoint import LESSON, git, write
from tests.test_scenarios import ScenarioCase, real_lesson_draft  # noqa: F401 - ScenarioCase is the harness

A, B, C, P, A0 = ident(1), ident(2), ident(3), ident(4), ident(5)


def pub(m: int) -> dict:
    return {"kind": "published", "by": "bot", "message_id": m}


def rec(*owners) -> dict:
    return record(LESSON, owners=list(owners))


def readable(i) -> str:
    return f"{i[3]}@{i[0]}/{i[1]}/{i[2]}"


def hist(m: int, i) -> dict:
    return {"date": "2027-01-05", "slot": "am", "pillar": "lesson", "headline": "Lesson", "urls": [], "status": "published",
            "lesson_id": LESSON, "message_id": m, "entry_id": f"{i[0]}/{i[1]}/{i[2]}/published"}


class GCase(ScenarioCase):
    def fresh_bare(self, n: int) -> None:
        self.bare = os.path.join(self.tmp, f"github-{n}.git")
        git(self.tmp, "init", "-q", "--bare", "-b", "main", self.bare)
        seed = os.path.join(self.tmp, f"seed-{n}")
        git(self.tmp, "clone", "-q", self.bare, seed)
        write(os.path.join(seed, ".gitattributes"), b"ledger.json -text\n")
        write(os.path.join(seed, "ledger.json"), b"[]\n")
        write(os.path.join(seed, "history.json"), b"[]\n")
        git(seed, "add", ".")
        git(seed, "commit", "-q", "-m", "seed")
        git(seed, "push", "-q", "origin", "HEAD:main")
        self.laptop = os.path.join(self.tmp, f"laptop-{n}")
        self.laptop_ready = False

    def clone_with(self, name: str, copy: list, history: list | None = None):
        r = self.runner(name, "1", "am")
        write(r.ledger, (json.dumps(copy, indent=2) + "\n").encode("utf-8"))
        if history:
            write(os.path.join(r.path, "history.json"), (json.dumps(history, indent=2) + "\n").encode("utf-8"))
        return r

    def all_orders(self, copies: list, histories: list | None = None, orders=None) -> bytes:
        """Saves the copies in every order (each on a fresh bare repo); returns the one resulting ledger.json."""
        histories = histories or [None] * len(copies)
        results = set()
        for n, order in enumerate(orders or itertools.permutations(range(len(copies)))):
            self.fresh_bare(n)
            clones = [self.clone_with(f"o{n}-c{i}", copies[i], histories[i]) for i in range(len(copies))]
            for i in order:
                self.save(clones[i])
            results.add(self.bare_bytes("ledger.json"))
        self.assertEqual(len(results), 1, "the result depends on the save order")
        pure = ledgerdoc.parse_doc(json.dumps(copies[0]))
        for copy in copies[1:]:
            pure = ledgerdoc.merge_docs(pure, ledgerdoc.parse_doc(json.dumps(copy)))
        self.assertEqual(ledgerdoc.dumps(ledgerdoc.doc_records(self.bare_doc())),
                         ledgerdoc.dumps(ledgerdoc.doc_records(pure)))  # real git + save script = the pure merge
        return results.pop()

    def kinds(self) -> set:
        return {json.loads(k)[0] for k in self.view().analyses[LESSON].open}

    def next_run_refused(self, run_id="900", alerts=1):
        before_sends, before_alerts = len(self.channel()), self.conflict_alerts()
        r = self.with_draft(f"next-{run_id}", run_id, "pm")
        _, exc = self.run_slot(r)
        self.assertIsInstance(exc, main.RunFailed)
        self.assertEqual(len(self.channel()), before_sends)  # 0 sends
        self.assertEqual(self.conflict_alerts() - before_alerts, alerts)
        self.save(r)
        return r

    def conflict_alerts(self) -> int:
        return sum("open conflict" in t for t in self.admin())

    def problems(self) -> str:
        return "\n".join(resolve.consistency_report(self.bare_doc(), self.bare_history()))

    def ok(self, **kw) -> str:
        code, out = self.resolve(yes=True, **kw)
        self.assertEqual(code, 0, out)
        return out

    def ack_all(self, primary=None):
        """Acknowledges every open key: K1 keys with --primary, the others in one more command."""
        keys = list(self.view().analyses[LESSON].open)
        k1 = [k for k in keys if json.loads(k)[0] == "K1"]
        if k1:
            self.ok(acknowledge=k1, primary=primary)
        if len(k1) < len(keys):
            self.ok(acknowledge=[k for k in keys if k not in k1])
        return keys


class G1to7(GCase):
    def test_g1_two_published_claims_k1_then_primary(self):
        self.all_orders([[rec(owner(A, facts=[pub(1)]))], [rec(owner(B, facts=[pub(2)]))]],
                        [[hist(1, A)], [hist(2, B)]])
        self.assertIn("K1", self.kinds())
        self.assertEqual(sorted(e["message_id"] for e in self.bare_history()), [1, 2])  # both history entries
        self.next_run_refused()
        self.assertNotIn("Problems: 0", self.problems())
        self.ok(owner=readable(A), published="1")
        self.ok(owner=readable(B), published="2")
        self.ack_all(primary="1")
        a = self.view().analyses[LESSON]
        self.assertEqual((a.state, a.open, a.k5), ("published", [], False))
        self.assertFalse(self.view().claimable(LESSON))  # stays published

    def test_g2_same_message_from_two_copies(self):
        copy = [rec(owner(B, seq=2, supersedes=sup((A, 1)), facts=[pub(5)]), owner(A, facts=[REL]))]
        self.all_orders([copy, json.loads(json.dumps(copy))])
        a = self.view().analyses[LESSON]
        self.assertEqual((a.state, a.message_id, a.open), ("published", 5, []))
        self.assertEqual(len(self.bare_doc().lessons[LESSON].owners), 2)  # both owners kept

    def test_g3_ambiguous_never_landed_then_b_claims_s1(self):
        self.fresh_bare(0)
        a_clone = self.clone_with("a", [rec(owner(A, facts=[REL]))])  # released locally, never on GitHub
        b = self.with_draft("b", "301", "mid")
        _, exc = self.run_slot(b)
        self.assertIsNone(exc)
        self.save(b)
        self.save(a_clone)  # A's save lands after B's claim at seq 1
        a = self.view().analyses[LESSON]
        self.assertEqual((a.state, self.kinds()), ("published", {"K2"}))
        self.assertEqual(len(self.channel()), 1)  # 1 delivered
        self.next_run_refused()
        self.ok(owner=readable(A), confirm_not_published=True)
        # C-22: every identity in the key needs a state resolution before the ack, B's too (the G3 row omits it).
        b_owner = next(k for k in self.bare_doc().lessons[LESSON].owners if json.loads(k)[1] == "301")
        self.ok(owner=readable(json.loads(b_owner)), published="900")
        self.ack_all()
        a = self.view().analyses[LESSON]
        self.assertEqual((a.state, a.message_id, a.open), ("published", 900, []))

    def test_g3_reverse_a_saves_first_and_b_claims_s2(self):
        self.fresh_bare(0)
        a_clone = self.clone_with("a", [rec(owner(A, facts=[REL]))])
        self.save(a_clone)
        b = self.with_draft("b", "302", "mid")
        _, exc = self.run_slot(b)
        self.assertIsNone(exc)
        self.save(b)
        a = self.view().analyses[LESSON]
        self.assertEqual((a.state, a.seq, a.open), ("published", 2, []))
        self.assertEqual(len(self.channel()), 1)

    def test_g4_three_nested_copies_six_orders(self):
        c1 = [rec(owner(A, facts=[REL]))]
        c2 = [rec(owner(B, seq=2, supersedes=sup((A, 1)), facts=[REL]), owner(A, facts=[REL]))]
        c3 = [rec(owner(C, seq=3, supersedes=sup((B, 2)), facts=[pub(9)]), owner(B, seq=2, supersedes=sup((A, 1)), facts=[REL]),
                  owner(A, facts=[REL]))]
        self.all_orders([c1, c2, c3])
        a = self.view().analyses[LESSON]
        self.assertEqual((a.state, a.seq, a.message_id, a.open), ("published", 3, 9, []))
        self.assertEqual(len(self.bare_doc().lessons[LESSON].owners), 3)

    def test_g5_ack_refused_while_live_then_stale_copy_then_new_owner(self):
        self.fresh_bare(0)
        stale = self.clone_with("stale", [rec(owner(A))])
        for name, copy in (("a", [rec(owner(A))]), ("b", [rec(owner(B))])):
            self.save(self.clone_with(name, copy))
        self.assertEqual(self.kinds(), {"K2"})
        before = self.bare_bytes("ledger.json")
        code, out = self.resolve(acknowledge=list(self.view().analyses[LESSON].open), yes=True)
        self.assertEqual(code, resolve.REFUSED, out)  # an owner is live
        self.assertEqual(self.bare_bytes("ledger.json"), before)  # nothing written
        self.ok(owner=readable(A), not_published=True)
        self.ok(owner=readable(B), not_published=True)
        self.ack_all()
        self.assertEqual(self.view().analyses[LESSON].open, [])
        self.save(stale)  # a stale copy without the ack
        self.assertEqual(self.view().analyses[LESSON].open, [])  # still cleared
        self.save(self.clone_with("c", [rec(owner(C))]))  # a new owner at seq 1
        self.assertIn("K2", self.kinds())  # a new key
        self.next_run_refused()  # and its alert

    def test_g6_two_live_owners_at_different_seq(self):
        self.all_orders([[rec(owner(A))], [rec(owner(B, seq=2, supersedes=[]))]])
        a = self.view().analyses[LESSON]
        self.assertTrue(a.k5)
        self.assertTrue({"K3a"} <= self.kinds())
        self.assertIsNone(json.loads(ledgerdoc.dumps(ledgerdoc.doc_records(self.bare_doc())))[-1]["owner"])
        self.next_run_refused()
        self.assertIn("K5", self.problems())
        self.ok(owner=readable(A), not_published=True)
        self.ok(owner=readable(B), not_published=True)
        self.ack_all()
        self.assertTrue(self.view().claimable(LESSON))

    def test_g7_k4_corruption_across_three_clones(self):
        self.all_orders([[rec(owner(A, base_tip=x * 40))] for x in "abd"])
        self.assertEqual(self.kinds(), {"K4f"})
        self.assertFalse(self.view().claimable(LESSON))
        self.next_run_refused()


class G9to15(GCase):
    def test_g9_hand_written_seq_3_with_empty_supersedes(self):
        self.all_orders([[rec(owner(A))], [rec(owner(B, seq=3, supersedes=[]))], [rec(owner(A, facts=[REL]))]])
        self.assertEqual(self.kinds(), {"K3a"})
        self.next_run_refused()
        self.assertNotIn("Problems: 0", self.problems())
        self.ok(owner=readable(A), confirm_not_published=True)
        self.ok(owner=readable(B), not_published=True)
        self.ack_all()
        self.assertTrue(self.view().claimable(LESSON))

    def test_g10_u27_through_three_clones(self):
        self.all_orders([[rec(owner(A))], [rec(owner(B, seq=3, supersedes=sup((P, 2))))],
                         [rec(owner(P, seq=2, supersedes=sup((A0, 1)), facts=[REL]), owner(A0, facts=[REL]))]])
        self.assertTrue({"K4i", "K2", "K7"} <= self.kinds())
        self.save(self.clone_with("release-a", [rec(owner(A, facts=[REL]))]))  # a later bot release
        self.assertFalse(self.view().claimable(LESSON))  # still blocked
        self.next_run_refused()

    def test_g11_shared_token_then_full_identity_resolution(self):
        o2 = ident(6, token=TOKENS[0])
        self.all_orders([[rec(owner(A, facts=[REL]))], [rec(owner(o2, seq=2, supersedes=sup((A, 1))), owner(A, facts=[REL]))],
                         [rec(owner(A, facts=[REL]))]])
        self.assertEqual(self.kinds(), {"K6"})
        self.next_run_refused()
        code, out = self.resolve(owner=TOKENS[0], not_published=True)
        self.assertEqual(code, resolve.REFUSED, out)  # the bare token is ambiguous
        self.assertIn(readable(A), out)
        self.assertIn(readable(o2), out)
        self.ok(owner=readable(A), confirm_not_published=True)
        self.ok(owner=readable(o2), not_published=True)
        self.ack_all()
        self.assertEqual(self.view().analyses[LESSON].open, [])

    def test_g12_published_and_a_second_identity_with_the_same_token(self):
        self.all_orders([[rec(owner(A, facts=[pub(11)]))], [rec(owner(ident(6, token=TOKENS[0])))]])
        a = self.view().analyses[LESSON]
        self.assertIn("K6", self.kinds())
        self.assertEqual(a.state, "published")
        facts = {k: [f["kind"] for f in o.facts.values()] for k, o in self.bare_doc().lessons[LESSON].owners.items()}
        self.assertEqual(facts[canon(A)], ["published"])  # facts per identity, never mixed
        self.assertEqual(facts[canon(ident(6, token=TOKENS[0]))], [])
        self.next_run_refused()

    def test_g13_supersedes_values_v1_v2_v1(self):
        v1 = [rec(owner(B, seq=2, supersedes=sup((P, 1))), owner(P, facts=[REL]))]
        v2 = [rec(owner(B, seq=2, supersedes=sup((P, 1), (C, 1))), owner(P, facts=[REL]), owner(C, facts=[REL]))]
        self.fresh_bare(0)
        clones = [self.clone_with(f"c{i}", copy) for i, copy in enumerate((v1, v2, v1))]
        for clone in clones:
            self.save(clone)
            if clone is not clones[0]:
                self.assertTrue({"K3e", "K4f"} <= self.kinds())  # open after every save
        complete = [rec(owner(B, seq=2, supersedes=sup((P, 1), (C, 1)), facts=[REL]), owner(P, facts=[REL]), owner(C, facts=[REL]))]
        self.save(self.clone_with("complete", complete))
        self.assertTrue({"K3e", "K4f"} <= self.kinds())
        self.next_run_refused()

    def test_g14_seq_values_a_b_c_with_an_ack_between_saves(self):
        self.fresh_bare(0)
        clones = [self.clone_with(f"c{i}", [rec(owner(A, seq=s))]) for i, s in enumerate((1, 2, 3))]
        self.save(clones[0])
        self.save(clones[1])
        k4f = [k for k in self.view().analyses[LESSON].open if json.loads(k)[0] == "K4f"]
        self.assertEqual(len(k4f), 1)
        self.ok(owner=readable(A), not_published=True)
        self.ok(acknowledge=k4f)
        self.save(clones[2])
        rec_ = self.bare_doc().lessons[LESSON]
        self.assertIn(k4f[0], {canon(e["key"]) for e in rec_.acks.values()})  # the ack is kept
        open_k4f = [k for k in self.view().analyses[LESSON].open if json.loads(k)[0] == "K4f"]
        self.assertEqual(len(open_k4f), 2)  # (A,C) and (B,C) pairs open; the acked pair stays acked
        self.assertNotIn(k4f[0], open_k4f)
        self.next_run_refused()

    def test_g15_three_identities_one_token_old_ack_stays_valid(self):
        i1, i2, i3 = (ident(n, token=TOKENS[0]) for n in (1, 2, 3))
        self.fresh_bare(0)
        self.save(self.clone_with("c1", [rec(owner(i1, facts=[REL]))]))
        self.save(self.clone_with("c2", [rec(owner(i2, facts=[REL]))]))
        k6 = [k for k in self.view().analyses[LESSON].open if json.loads(k)[0] == "K6"]
        self.ok(owner=readable(i1), confirm_not_published=True)
        self.ok(owner=readable(i2), confirm_not_published=True)
        self.ok(acknowledge=k6)
        self.assertNotIn("K6", self.kinds())
        self.save(self.clone_with("c3", [rec(owner(i3))]))  # C arrives live
        open_k6 = [k for k in self.view().analyses[LESSON].open if json.loads(k)[0] == "K6"]
        self.assertEqual(len(open_k6), 2)  # (A,C) and (B,C)
        self.assertNotIn(k6[0], open_k6)  # the old ack is still valid
        code, out = self.resolve(acknowledge=open_k6, yes=True)
        self.assertEqual(code, resolve.REFUSED, out)  # refused until C is resolved
        self.next_run_refused()


if __name__ == "__main__":
    unittest.main()
