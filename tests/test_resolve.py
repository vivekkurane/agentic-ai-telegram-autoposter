"""`--resolve-lesson` against real git: a bare "GitHub" repo, a laptop clone and a second clone that moves the tip.

Covers U34, U60 to U65 (command side), U71, U74, U85, U86, U93, U99 (command side), U102, U102b, U109, E2b/E2c
(command side), E9 (`--not-published` refused), the C-45 propagation identity, the three C-46 outcomes with their
exit codes, and C-47 limits reaching the command as INCOMPLETE. Only git runs for real; nothing talks to Telegram.
"""
import ast
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from autopost import evidence, gitops, ledgerdoc, lessonrec, resolve
from autopost.ledgerio import canon, digest
from autopost.resolve import Request
from tests.lessonfix import PUB, REL, RNOT, RPUB, TOKENS, ident, owner, record, res, sup
from tests.test_checkpoint import GitFaults, git, read, rmtree, write

GIT = shutil.which("git")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = datetime(2027, 1, 5, 12, 0, tzinfo=timezone.utc)
LESSONS = {"x", "a", "b", "cc", "d"}
HEX = "f" * 32  # a token that belongs to no identity


def slot(i: list, lesson: str, status: str = "publishing", **extra) -> dict:
    """A slot record whose current attempt is identity i (S2 source for `lesson`)."""
    rec = {"slot_id": i[0], "date": i[0][:10], "slot": "am", "pillar": "lesson", "status": status, "run_id": i[1],
           "attempts": i[2], "claim_token": i[3], "lesson_id": lesson, "headline": f"Lesson {lesson}", "urls": []}
    rec.update(extra)
    return rec


def quarantine(*items, acks=(), attributions=()) -> dict:
    return {"slot_id": "lesson-quarantine", "kind": "lesson_quarantine", "malformed": list(items),
            "acks": list(acks), "attributions": list(attributions)}


def key(*arr) -> str:
    return canon(list(arr))


def k4m(item) -> str:
    return key("K4m", digest(item))


@unittest.skipIf(GIT is None, "needs git (always present on the GitHub runner)")
class ResolveCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(rmtree, self.tmp)
        gitconfig = os.path.join(self.tmp, "gitconfig")
        write(gitconfig, b"")
        env = {"GIT_CONFIG_GLOBAL": gitconfig, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "Laptop User", "GIT_AUTHOR_EMAIL": "me@example.com",
               "GIT_COMMITTER_NAME": "Laptop User", "GIT_COMMITTER_EMAIL": "me@example.com"}
        self.faults = GitFaults()
        for patcher in (mock.patch.dict(os.environ, env), mock.patch.object(gitops, "runner", self.faults)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.bare = os.path.join(self.tmp, "github.git")
        git(self.tmp, "init", "-q", "--bare", "-b", "main", self.bare)
        self.other = os.path.join(self.tmp, "other")
        git(self.tmp, "clone", "-q", self.bare, self.other)
        git(self.other, "checkout", "-q", "-B", "main")
        self.laptop = os.path.join(self.tmp, "laptop")
        self.cloned = False

    # -- state on "GitHub" --------------------------------------------------------------------------------------
    def push_from_other(self, records, history=None, message="state"):
        git(self.other, "pull", "-q", "origin", "main", check=False)
        write(os.path.join(self.other, ".gitattributes"), b"ledger.json -text\n")
        write(os.path.join(self.other, "ledger.json"), (json.dumps(records, indent=2) + "\n").encode())
        if history is not None:
            write(os.path.join(self.other, "history.json"), (json.dumps(history, indent=2) + "\n").encode())
        elif not os.path.exists(os.path.join(self.other, "history.json")):
            write(os.path.join(self.other, "history.json"), b"[]\n")
        git(self.other, "add", "-A")
        git(self.other, "commit", "-q", "--allow-empty", "-m", message)
        git(self.other, "push", "-q", "origin", "HEAD:main")

    def seed(self, records, history=None):
        self.push_from_other(records, history)
        if not self.cloned:
            git(self.tmp, "clone", "-q", self.bare, self.laptop)
            self.cloned = True
        else:
            self.pull()

    def pull(self):
        git(self.laptop, "pull", "-q", "--ff-only", "origin", "main")

    def tip(self) -> str:
        return git(self.bare, "rev-parse", "main").stdout.decode().strip()

    def remote_bytes(self, name="ledger.json") -> bytes:
        return git(self.bare, "show", f"main:{name}").stdout

    def remote_doc(self):
        return ledgerdoc.parse_doc(self.remote_bytes())

    def remote_view(self):
        return ledgerdoc.view(self.remote_doc())

    def remote_history(self):
        return json.loads(self.remote_bytes("history.json"))

    # -- the command --------------------------------------------------------------------------------------------
    def cmd(self, lesson=None, *, pull=True, **kw):
        if pull:
            self.pull()
        lines: list[str] = []
        code = resolve.run(Request(lesson_id=lesson, **kw), self.laptop, lesson_ids=LESSONS, now=NOW, out=lines.append)
        return code, "\n".join(lines)

    def refused(self, lesson=None, **kw) -> str:
        before = self.tip()
        code, out = self.cmd(lesson, **kw)
        self.assertEqual(code, resolve.REFUSED, out)
        self.assertIn("Nothing was written.", out)
        self.assertEqual(self.tip(), before)
        return out

    def written(self, lesson=None, code=0, **kw) -> str:
        before = self.tip()
        got, out = self.cmd(lesson, yes=True, **kw)
        self.assertEqual(got, code, out)
        self.assertNotEqual(self.tip(), before, out)
        self.assertEqual(git(self.bare, "rev-parse", "main^").stdout.decode().strip(), before)  # one commit on T
        return out

    def preview(self, lesson=None, code=0, **kw) -> str:
        before = self.tip()
        got, out = self.cmd(lesson, **kw)
        self.assertEqual(got, code, out)
        self.assertIn("Preview only: nothing was written.", out)
        self.assertEqual(self.tip(), before)
        return out


# --- request checks ------------------------------------------------------------------------------------------------

X1 = ident(1, slot="2027-01-05-1000-IST", run="101")


class RequestChecksU85(ResolveCase):
    def setUp(self):
        super().setUp()
        self.seed([record("x", owners=[owner(X1)])])

    def test_u85_int_plus_refused_tip_unchanged(self):
        r = lessonrec.readable(X1)
        for value in ("0", "-3", "1.5", "abc", "https://t.me/AgenticAIGenAI/0", " "):
            out = self.refused("x", owner=r, published=value)
            self.assertIn("not a message ID", out)
        k1 = key("K1", lessonrec.pair([X1, 1], [ident(2), 2]))
        self.assertIn("not a message ID", self.refused("x", acknowledge=[k1], primary="0"))

    def test_link_form_accepted(self):
        self.assertEqual(resolve.message_id("https://t.me/AgenticAIGenAI/42"), 42)
        self.assertEqual(resolve.message_id(" 7 "), 7)

    def test_shape_refusals(self):
        r = lessonrec.readable(X1)
        self.assertIn("exactly one action", self.refused("x"))
        self.assertIn("exactly one action", self.refused("x", owner=r, published="5", not_published=True))
        self.assertIn("--quarantine takes no lesson", self.refused("x", quarantine=True, acknowledge=[k4m("q")]))
        self.assertIn("--quarantine works only", self.refused(None, quarantine=True, owner=r, not_published=True))
        self.assertIn("name the lesson", self.refused(None, owner=r, not_published=True))
        self.assertIn("name the lesson", self.refused("x/../y", owner=r, not_published=True))
        self.assertIn("not in curriculum.json", self.refused("zz", owner=r, not_published=True))
        self.assertIn("needs --owner", self.refused("x", not_published=True))
        self.assertIn("--owner goes only", self.refused("x", owner=r, acknowledge=[k4m("q")]))
        self.assertIn("--primary goes only", self.refused("x", owner=r, published="5", primary="5"))

    def test_keys_must_be_exact_json(self):
        self.assertIn("not a key", self.refused("x", acknowledge=["all"]))
        self.assertIn("not a well-formed key", self.refused("x", acknowledge=['["K4m", "abc"]']))
        self.assertIn("cannot be acknowledged", self.refused("x", acknowledge=['["K5"]']))
        k1p = key("K1p", lessonrec.pair(1, 2))
        self.assertIn("cannot be acknowledged", self.refused("x", acknowledge=[k1p]))

    def test_owner_prefix_rules(self):
        self.assertIn("no identity of lesson x", self.refused("x", owner="abc", not_published=True))
        self.assertIn("--owner must be", self.refused("x", owner="not hex!", not_published=True))
        # Two identities share a prefix: refused, both listed, never picked.
        other = ident(1, slot="2027-01-06-1000-IST", run="7", token=TOKENS[0][:31] + "2")
        self.seed([record("x", owners=[owner(X1, 1, facts=[REL]), owner(other, 2, sup((X1, 1)))])])
        out = self.refused("x", owner=TOKENS[0][:20], not_published=True)
        self.assertIn("matches several identities", out)
        self.assertIn(lessonrec.readable(X1), out)
        self.assertIn(lessonrec.readable(other), out)


# --- the laptop copy must be GitHub's tip, byte for byte (C-33, C-40a, C-42b) ---------------------------------------

class MovingTipU93U109(ResolveCase):
    def setUp(self):
        super().setUp()
        self.item = '{"note": "damaged"}'  # evidence-free
        self.seed([record("x", owners=[owner(X1, facts=[REL])], malformed=[self.item])])
        self.k = k4m(self.item)

    def test_u93a_behind_ahead_modified(self):
        # Behind: GitHub moved on.
        self.push_from_other([record("x", owners=[owner(X1, facts=[REL])], malformed=[self.item])], message="move")
        self.assertIn("run git pull first", self.refused("x", acknowledge=[self.k], yes=True, pull=False))
        self.pull()
        # Ahead: a local commit (also U109: a slot attempt only in the local copy is never read).
        local = [record("x", owners=[owner(X1, facts=[REL])], malformed=[self.item]), slot(X1, "x")]
        write(os.path.join(self.laptop, "ledger.json"), json.dumps(local).encode())
        git(self.laptop, "commit", "-q", "-am", "local")
        self.assertIn("is not GitHub's tip", self.refused("x", acknowledge=[self.k], yes=True, pull=False))
        git(self.laptop, "reset", "-q", "--hard", "origin/main")
        # Modified ledger.json (even a single trailing space).
        path = os.path.join(self.laptop, "ledger.json")
        write(path, read(path) + b" ")
        self.assertIn("byte-identical", self.refused("x", acknowledge=[self.k], yes=True, pull=False))
        git(self.laptop, "checkout", "--", "ledger.json")
        # history.json with a local change.
        write(os.path.join(self.laptop, "history.json"), b"[{}]\n")
        self.assertIn("history.json has local changes", self.refused("x", acknowledge=[self.k], yes=True, pull=False))
        git(self.laptop, "checkout", "--", "history.json")
        # Clean again: the same command now works.
        out = self.written("x", acknowledge=[self.k])
        self.assertIn(resolve.K4M_WARNING, out)

    def test_u93b_tip_moves_between_fetch_and_push(self):
        m2 = '{"note": "second"}'
        moved = [record("x", owners=[owner(X1, facts=[REL]), owner(ident(2), 2, sup((X1, 1)))], malformed=[self.item, m2])]
        self.faults.before_push = lambda: self.push_from_other(moved, message="another run")
        code, out = self.cmd("x", acknowledge=[self.k], yes=True)
        self.assertEqual(code, resolve.REFUSED, out)
        self.assertIn("GitHub moved on", out)
        self.assertEqual(self.remote_bytes(), (json.dumps(moved, indent=2) + "\n").encode())  # nothing merged
        self.assertIn("push-rejected", self.faults.events)
        # Re-run on the new tip: the new keys show; acknowledging the old key alone still works.
        a = self.remote_view().analyses["x"]
        self.assertIn(k4m(m2), a.open)
        self.written("x", acknowledge=[self.k])
        self.assertIn(k4m(m2), self.remote_view().analyses["x"].open)

    def test_u93c_preview_then_tip_moves_then_yes(self):
        self.preview("x", acknowledge=[self.k])
        # Another copy acknowledges the key meanwhile (U93d: already acknowledged elsewhere).
        acked = [record("x", owners=[owner(X1, facts=[REL])], malformed=[self.item], acks=[{"key": json.loads(self.k)}])]
        self.push_from_other(acked, message="acked elsewhere")
        self.assertIn("run git pull first", self.refused("x", acknowledge=[self.k], yes=True, pull=False))
        before = self.tip()
        code, out = self.cmd("x", acknowledge=[self.k], yes=True)
        self.assertEqual(code, 0, out)
        self.assertIn("already acknowledged on GitHub", out)
        self.assertEqual(self.tip(), before)

    def test_ambiguous_push_reports_unknown(self):
        self.faults.land_but_fail = 1
        code, out = self.cmd("x", acknowledge=[self.k], yes=True)
        self.assertEqual(code, resolve.UNKNOWN, out)
        self.assertIn("push result is unknown", out)

    def test_commit_is_yours_not_the_bots(self):
        self.written("x", acknowledge=[self.k])
        author = git(self.bare, "log", "-1", "--format=%an <%ae>|%cn", "main").stdout.decode().strip()
        self.assertEqual(author, "Laptop User <me@example.com>|Laptop User")
        self.assertEqual(git(self.bare, "rev-list", "--count", "main").stdout.decode().strip(), "2")


# --- K4m acknowledgement gate (U86) --------------------------------------------------------------------------------

class K4mGateU86(ResolveCase):
    def test_u86_exact_key_preview_and_yes(self):
        item = '{"note": "x"}'
        self.seed([record("x", owners=[owner(X1, facts=[REL])], malformed=[item])])
        k = k4m(item)
        before_item = self.remote_doc().lessons["x"].malformed[canon(item)]
        self.assertIn("not a key", self.refused("x", acknowledge=["all"]))
        self.assertIn("not an open key", self.refused("x", acknowledge=[key("K4m", "0" * 64)]))
        self.assertIn("not a well-formed key", self.refused("x", acknowledge=['["K4m"]']))
        out = self.preview("x", acknowledge=[k])
        self.assertIn(item, out)
        self.assertIn(resolve.K4M_WARNING, out)
        self.written("x", acknowledge=[k])
        doc = self.remote_doc()
        self.assertEqual(list(doc.lessons["x"].acks.values()), [{"key": json.loads(k)}])
        self.assertEqual(doc.lessons["x"].malformed[canon(item)], before_item)  # byte-identical item
        report = "\n".join(resolve.consistency_report(doc, []))
        self.assertIn("Resolved: 1", report)
        self.assertIn(item, report)
        self.assertNotIn(k, self.remote_view().analyses["x"].open)

    def test_evidence_bearing_item_refused_listing_what_is_missing(self):
        item = json.dumps({"slot_id": X1[0], "run_id": X1[1], "attempt": X1[2], "token": X1[3]})
        self.seed([record("x", owners=[owner(ident(2), facts=[REL])], malformed=[item])])
        out = self.refused("x", acknowledge=[k4m(item)], yes=True)
        self.assertIn("attributions", out)
        self.assertIn("--recover", "\n".join(resolve.consistency_report(self.remote_doc(), [])))

    def test_u102f_record_scope(self):
        item = '{"note": "q"}'
        self.seed([record("x", owners=[owner(X1, facts=[REL])], malformed=[item]),
                   quarantine(item, acks=[{"key": json.loads(k4m(item))}])])
        v = self.remote_view()
        self.assertNotIn(k4m(item), v.quarantine_open)
        self.assertIn(k4m(item), v.analyses["x"].open)  # the quarantine's ack does not cover x's copy
        out = self.refused(None, quarantine=True, acknowledge=[key("K4m", "1" * 64)])
        self.assertIn("not an open quarantine key", out)
        code, out = self.cmd(None, quarantine=True, acknowledge=[k4m(item)], yes=True)
        self.assertIn("already acknowledged on GitHub", out)
        self.written("x", acknowledge=[k4m(item)])
        self.assertTrue(self.remote_view().claimable("x"))


# --- state resolutions -----------------------------------------------------------------------------------------------

class StateResolutions(ResolveCase):
    def test_u71_absent_identity(self):
        r = ident(5, slot="2027-01-04-1000-IST", run="55")  # no copy holds R
        b = ident(2)
        integrity = {"kind": "integrity_error", "by": "bot", "ref": r}
        self.seed([record("x", owners=[owner(b, 2, sup((r, 1)), facts=[REL, integrity])], resolutions=res((b, RNOT)))])
        k = key("K4i", b, r)
        a = self.remote_view().analyses["x"]
        self.assertIn(k, a.open)
        out = self.refused("x", acknowledge=[k], yes=True)
        self.assertIn(f"identity {lessonrec.readable(r)} has no state resolution", out)
        self.assertIn("no identity of lesson x", self.refused("x", owner=r[3][:8], not_published=True))
        self.written("x", owner=lessonrec.readable(r), not_published=True)
        self.assertEqual(self.remote_doc().lessons["x"].resolutions_of(canon(r)), [RNOT])
        self.written("x", acknowledge=[k])
        self.assertTrue(self.remote_view().claimable("x"))

    def test_u74_published_plus_released(self):
        o = X1
        self.seed([record("x", owners=[owner(o, facts=[PUB(7), REL])])])
        a = self.remote_view().analyses["x"]
        k4c = key("K4c", o, lessonrec.pair(["pub", 7], ["rel"]))
        self.assertEqual(a.state, "published")
        self.assertIn(k4c, a.open)
        self.written("x", owner=o[3], published="7")
        a = self.remote_view().analyses["x"]
        self.assertEqual(sorted(a.open), [k4c])  # no new key
        self.written("x", acknowledge=[k4c])
        a = self.remote_view().analyses["x"]
        self.assertEqual((a.open, a.state), ([], "published"))
        self.assertFalse(self.remote_view().claimable("x"))
        # --not-published on that owner is refused (E9): it is recorded as published.
        self.assertIn("recorded as published", self.refused("x", owner=o[3], not_published=True))

    def test_u74_not_published_opens_k4c(self):
        self.seed([record("x", owners=[owner(X1, facts=[PUB(7), REL])], resolutions=res((X1, RNOT)))])
        a = self.remote_view().analyses["x"]
        self.assertIn(key("K4c", X1, lessonrec.pair(["pub", 7], ["notpub"])), a.open)

    def test_e10c_published_brings_claim_slot_and_history_into_agreement(self):
        # A live owner after an uncertain send: the slot is `publishing`, history has nothing.
        self.seed([record("x", owners=[owner(X1)]), slot(X1, "x", page_url="https://telegra.ph/p")], [])
        self.assertFalse(self.remote_view().claimable("x"))
        out = self.preview("x", owner=X1[3][:6], published="https://t.me/AgenticAIGenAI/321")
        self.assertIn("history.json += one published entry", out)
        self.written("x", owner=X1[3][:6], published="321")
        doc = self.remote_doc()
        (s,) = doc.slots
        self.assertEqual((s["status"], s["message_id"], s["resolved_by"], s["resolved_as"]), ("published", 321, "manual", "published"))
        (h,) = self.remote_history()
        self.assertEqual((h["status"], h["message_id"], h["lesson_id"], h["resolved"]), ("published", 321, "x", "manual"))
        self.assertEqual(h["entry_id"], f"{X1[0]}/{X1[1]}/{X1[2]}/published")
        self.assertEqual(h["page_url"], "https://telegra.ph/p")
        a = self.remote_view().analyses["x"]
        self.assertEqual((a.state, a.message_id), ("published", 321))
        self.assertEqual(resolve.consistency_report(doc, self.remote_history())[0], "Problems: 0")
        # Running it again changes nothing.
        self.assertIn("already has this resolution", self.refused("x", owner=X1[3], published="321"))

    def test_e2c_not_published_frees_the_lesson(self):
        self.seed([record("x", owners=[owner(X1)]), slot(X1, "x", page_url="https://telegra.ph/p")], [])
        out = self.preview("x", owner=lessonrec.readable(X1), not_published=True)
        self.assertIn(resolve.NOT_PUBLISHED_WARNING, out)
        self.written("x", owner=lessonrec.readable(X1), not_published=True)
        v = self.remote_view()
        self.assertTrue(v.claimable("x"))
        (s,) = self.remote_doc().slots
        self.assertEqual((s["status"], s["resolved_as"], s["orphan_page"]), ("failed", "not_published", "https://telegra.ph/p"))
        self.assertNotIn("page_url", s)
        self.assertEqual(self.remote_history(), [])

    def test_confirm_not_published_needs_a_released_owner(self):
        self.seed([record("x", owners=[owner(X1)])])
        self.assertIn("still live", self.refused("x", owner=X1[3], confirm_not_published=True))
        self.seed([record("x", owners=[owner(X1, facts=[REL])])])
        self.written("x", owner=X1[3], confirm_not_published=True)

    def test_message_used_elsewhere_refused(self):
        y = ident(2, slot="2027-01-04-1000-IST", run="9")
        self.seed([record("x", owners=[owner(X1)]), record("b", owners=[owner(y, facts=[PUB(50)])]),
                   {"slot_id": "2027-01-03-1000-IST", "status": "published", "message_id": 60, "date": "2027-01-03", "slot": "am"}],
                  [{"date": "2027-01-02", "status": "published", "message_id": 70, "headline": "Old post", "urls": []}])
        self.assertIn("already recorded for lesson b", self.refused("x", owner=X1[3], published="50"))
        self.assertIn("already recorded for slot", self.refused("x", owner=X1[3], published="60"))
        self.assertIn("already in history.json", self.refused("x", owner=X1[3], published="70"))

    def test_e2b_non_lesson_record_has_nothing_to_resolve(self):
        self.seed([{"slot_id": "2027-01-05-1000-IST", "status": "publishing", "run_id": "7", "attempts": 1,
                    "date": "2027-01-05", "slot": "am", "pillar": "tools"}])
        self.assertIn("no identity of lesson x", self.refused("x", owner="abcd", not_published=True))
        self.assertIn("name the lesson", self.refused(None, owner="abcd", not_published=True))


# --- K1 primaries (U60 to U65, command side) -------------------------------------------------------------------------

A, B, C = ident(1), ident(2), ident(3)


class K1PrimaryU60U65(ResolveCase):
    def pair(self, *extra_owners, resolutions=(), acks=()):
        owners = [owner(A, 1, facts=[PUB(1)]), owner(B, 2, sup((A, 1)), facts=[PUB(2)]), *extra_owners]
        return record("x", owners=owners, resolutions=res(*resolutions), acks=list(acks))

    K = key("K1", lessonrec.pair([A, 1], [B, 2]))

    def test_u61_both_owners_need_manual_published(self):
        self.seed([self.pair()])
        self.assertIn("needs --primary", self.refused("x", acknowledge=[self.K]))
        self.written("x", owner=A[3], published="1")
        out = self.refused("x", acknowledge=[self.K], primary="1")
        self.assertIn(f"{lessonrec.readable(B)} needs a manual --published 2", out)
        self.written("x", owner=B[3], published="2")
        self.preview("x", acknowledge=[self.K], primary="1")
        self.written("x", acknowledge=[self.K], primary="1")
        a = self.remote_view().analyses["x"]
        self.assertNotIn(self.K, a.open)
        self.assertEqual((a.message_id, a.k1p), (1, []))

    def test_u60_invalid_primary_refused(self):
        self.seed([self.pair(resolutions=((A, RPUB(1)), (B, RPUB(2))))])
        out = self.refused("x", acknowledge=[self.K], primary="9")
        self.assertIn("primary 9 has no manual published resolution", out)

    def test_u60_hand_written_unconfirmed_primary_is_not_valid(self):
        self.seed([self.pair(resolutions=((A, RPUB(1)), (B, RPUB(2))), acks=[{"key": json.loads(self.K), "primary": 9}])])
        a = self.remote_view().analyses["x"]
        self.assertIn(self.K, a.open)
        self.assertEqual(a.k1p, [])

    def test_u64_primary_change_refused(self):
        self.seed([self.pair(resolutions=((A, RPUB(1)), (B, RPUB(2))), acks=[{"key": json.loads(self.K), "primary": 1}])])
        self.assertIn("already acknowledged", self.cmd("x", acknowledge=[self.K], primary="2")[1])
        # The recorded entry is valid, so the key is acked; a different primary for it is never written.
        doc = self.remote_doc()
        self.assertEqual([e["primary"] for e in doc.lessons["x"].acks.values()], [1])

    def test_u62_primary_outside_the_pair_and_u63_later_pairs(self):
        self.seed([self.pair(owner(C, 3, sup((B, 2)), facts=[PUB(3)]),
                             resolutions=((A, RPUB(1)), (B, RPUB(2)), (C, RPUB(3))))])
        a = self.remote_view().analyses["x"]
        keys = sorted(t for t in a.open if json.loads(t)[0] == "K1")
        self.assertEqual(len(keys), 3)
        bc = key("K1", lessonrec.pair([B, 2], [C, 3]))
        self.assertIn(bc, keys)
        self.written("x", acknowledge=[bc], primary="1")  # U62: outside the pair, confirmed
        # U63: the other pairs with M1 accepted, with M2 refused (it differs from the recorded primary? no: per key).
        rest = [k for k in keys if k != bc]
        self.assertIn("TWO PRIMARIES", "\n".join(resolve.consistency_report(self._with_ack(rest[0], 2), [])))
        self.written("x", acknowledge=rest, primary="1")
        a = self.remote_view().analyses["x"]
        self.assertEqual([t for t in a.open if json.loads(t)[0] in ("K1", "K1p")], [])
        self.assertEqual((a.message_id, a.k1p), (1, []))

    def _with_ack(self, k, primary):
        doc = self.remote_doc()
        e = {"key": json.loads(k), "primary": primary}
        doc.lessons["x"].acks[canon(e)] = e
        return ledgerdoc.parse_doc(ledgerdoc.dumps(ledgerdoc.doc_records(doc)))

    def test_u65_exact_key_only(self):
        self.seed([self.pair(resolutions=((A, RPUB(1)), (B, RPUB(2))))])
        near = key("K1", lessonrec.pair([A, 1], [B, 3]))
        self.assertIn("not an open key", self.refused("x", acknowledge=[near], primary="1"))
        near2 = key("K1", lessonrec.pair([A, 1], [C, 2]))
        self.assertIn("not an open key", self.refused("x", acknowledge=[near2], primary="1"))

    def test_primary_only_with_k1(self):
        item = '{"note": "x"}'
        self.seed([record("x", owners=[owner(X1, facts=[REL])], malformed=[item])])
        self.assertIn("--primary goes only with a K1 key", self.refused("x", acknowledge=[k4m(item)], primary="1"))


# --- recovery (U99, U102, U102b, C-45, C-46, C-47) -------------------------------------------------------------------

X = ident(1, slot="2027-01-05-1000-IST", run="201")
Y = ident(2, slot="2027-01-04-1400-IST", run="202")


def owner_text(i, facts=()):
    return {"slot_id": i[0], "run_id": i[1], "attempt": i[2], "token": i[3], "seq": 1, "facts": list(facts)}


M = 444
ITEM = json.dumps({"owner": owner_text(X, [PUB(M)]), "previous": [owner_text(Y)]})  # damaged; X published, Y live


class RecoveryU102(ResolveCase):
    def seed_u102(self):
        self.seed([slot(X, "a"), record("b", owners=[owner(Y)]), quarantine(ITEM)], [])

    def claimable(self):
        v = self.remote_view()
        return {lesson: v.claimable(lesson) for lesson in ("a", "b", "cc")}

    def test_u102_identity_level_recovery(self):
        self.seed_u102()
        qk = k4m(ITEM)
        self.assertEqual(self.claimable(), {"a": False, "b": False, "cc": False})
        # (1) --recover, no lesson argument.
        self.assertIn("not an item of the quarantine", self.refused(None, quarantine=True, recover=key("K4m", "2" * 64)))
        out = self.preview(None, quarantine=True, recover=qk)
        self.assertIn(f"C({lessonrec.readable(X)}) = a", out)
        self.assertIn(f"C({lessonrec.readable(Y)}) = b", out)
        out = self.written(None, quarantine=True, recover=qk)
        self.assertIn("Outcome: RECOVERED", out)
        doc = self.remote_doc()
        self.assertEqual(sorted((json.dumps(e["identity"]), e["lesson_id"]) for e in doc.quarantine.attributions.values()),
                         sorted([(json.dumps(X), "a"), (json.dumps(Y), "b")]))
        # C-45: the identical item in every required lesson.
        for lesson in ("a", "b"):
            (copy,) = doc.lessons[lesson].malformed.values()
            self.assertEqual((type(copy), copy, digest(copy)), (str, ITEM, digest(ITEM)))
        self.assertEqual(self.claimable(), {"a": False, "b": False, "cc": False})
        # Running --recover again writes nothing.
        code, out = self.cmd(None, quarantine=True, recover=qk, yes=True)
        self.assertEqual(code, 0, out)
        self.assertIn("Nothing new to write.", out)
        # (2) X published M in a, then (3) a's copy acknowledged.
        self.assertIn(f"publication {M}", self.refused("a", acknowledge=[qk]))
        self.written("a", owner=lessonrec.readable(X), published=str(M))
        self.written("a", acknowledge=[qk])
        a = self.remote_view().analyses["a"]
        self.assertEqual((a.open, a.state, a.message_id), ([], "published", M))
        self.assertEqual(self.claimable(), {"a": False, "b": False, "cc": False})
        # (4) the quarantine and b's copy are refused, listing Y.
        for lesson, kw in (("b", {}), (None, {"quarantine": True})):
            out = self.refused(lesson, acknowledge=[qk], **kw)
            self.assertIn(canon(Y), out)
        # (5) resolve Y in b; (6) b's copy, then the quarantine.
        self.written("b", owner=Y[3], not_published=True)
        self.written("b", acknowledge=[qk])
        self.assertEqual(self.claimable(), {"a": False, "b": False, "cc": False})  # the quarantine still blocks
        self.written(None, quarantine=True, acknowledge=[qk])
        self.assertEqual(self.claimable(), {"a": False, "b": True, "cc": True})
        report = resolve.consistency_report(self.remote_doc(), self.remote_history())
        self.assertEqual(report[0], "Problems: 0", report)

    def test_evidence_free_item_has_nothing_to_recover(self):
        item = '{"note": 1}'
        self.seed([quarantine(item)], [])
        self.assertIn("nothing to recover", self.refused(None, quarantine=True, recover=k4m(item)))

    def test_u102b_misplaced_resolution_refused(self):
        self.seed_u102()
        self.written(None, quarantine=True, recover=k4m(ITEM))
        out = self.refused("a", owner=lessonrec.readable(Y), not_published=True)
        self.assertIn("attributed to lesson b", out)
        # A hand-written misplaced resolution satisfies nothing: b stays blocked.
        doc = self.remote_doc()
        doc.lessons["a"].resolutions.setdefault(canon(Y), {})[canon(RNOT)] = RNOT
        records = ledgerdoc.doc_records(doc)
        self.seed(json.loads(ledgerdoc.dumps(records)))
        self.assertIn(canon(Y), self.refused("b", acknowledge=[k4m(ITEM)]))
        self.assertFalse(self.remote_view().claimable("b"))

    def test_c46_conflicted_exit_3(self):
        # X is a present owner of b (S1) and the slot names a (S2): both candidates are recorded -> conflicted.
        item = json.dumps({"owner": owner_text(X)})
        self.seed([slot(X, "a"), record("b", owners=[owner(X, facts=[REL])]), quarantine(item)], [])
        out = self.written(None, code=3, quarantine=True, recover=k4m(item))
        self.assertIn("Outcome: RECORDED-BUT-CONFLICTED", out)
        self.assertIn("is conflicted (lessons a, b)", out)
        self.assertIn("can never be acknowledged in P1.2a", out)
        doc = self.remote_doc()
        self.assertEqual(len(doc.quarantine.attributions), 2)
        self.assertEqual({lesson for lesson in ("a", "b") if canon(item) in doc.lessons[lesson].malformed}, {"a", "b"})
        for lesson, kw in (("a", {}), ("b", {}), (None, {"quarantine": True})):
            self.assertIn("conflicted", self.refused(lesson, acknowledge=[k4m(item)], **kw))
        self.assertEqual({les: self.remote_view().claimable(les) for les in ("a", "b", "cc")}, {"a": False, "b": False, "cc": False})

    def test_c46_incomplete_exit_4_and_precedence(self):
        # A token with no identity (uncovered) together with a conflicted identity: INCOMPLETE wins and both are listed.
        item = json.dumps({"owner": owner_text(X), "reason": f"see {HEX}"})
        self.seed([slot(X, "a"), record("b", owners=[owner(X, facts=[REL])]), quarantine(item)], [])
        out = self.written(None, code=4, quarantine=True, recover=k4m(item))
        self.assertIn("Outcome: INCOMPLETE/UNRECOVERABLE", out)
        self.assertIn(f"token {HEX} has no full identity", out)
        self.assertIn("is conflicted", out)

    def test_c46_no_candidate_is_incomplete(self):
        z = ident(7, slot="2026-01-01-1000-IST", run="1")  # no S0/S1/S2 for Z (quarantine item)
        item = json.dumps(owner_text(z))
        self.seed([quarantine(item)], [])
        code, out = self.cmd(None, quarantine=True, recover=k4m(item), yes=True)
        self.assertEqual(code, 4, out)
        self.assertIn("has no candidate lesson", out)
        self.assertIn("Nothing new to write.", out)  # no attribution, no copy: the record is unchanged
        self.assertIn(k4m(item), self.remote_view().quarantine_open)

    def c47_items(self):
        deep = json.dumps({"owner": owner_text(X)})
        for _ in range(evidence.NEST_MAX + 1):
            deep = json.dumps({"wrapped": deep})
        arrays: object = "x"
        for _ in range(evidence.DEPTH_MAX + 2):
            arrays = [arrays]
        return (("NEST_MAX", deep), ("DEPTH_MAX", json.dumps(arrays)[:-1] + ", " + json.dumps(X) + "]"),
                ("ITEM_CHARS_MAX", json.dumps({"owner": owner_text(X), "pad": "a" * evidence.ITEM_CHARS_MAX})))

    def test_c47_hidden_identity_incomplete_nothing_written(self):
        for limit, item in self.c47_items()[:2]:
            with self.subTest(limit=limit):
                self.seed([slot(X, "a"), quarantine(item)], [])
                f = evidence.scan(item)
                self.assertTrue(f.evidence_bearing and f.incomplete.startswith(limit), f)
                before = self.tip()
                code, out = self.cmd(None, quarantine=True, recover=k4m(item), yes=True)
                self.assertEqual(code, 4, out)
                self.assertIn(f"scan incomplete ({limit}", out)
                self.assertIn("Nothing new to write.", out)
                self.assertEqual(self.tip(), before)
                self.assertIn(k4m(item), self.remote_view().quarantine_open)
                self.assertIn("scan incomplete", self.refused(None, quarantine=True, acknowledge=[k4m(item)]))

    def test_c47_visible_identity_recorded_but_incomplete(self):
        # The identity is read before the limit stops the scan: it is attributed and the item copied (more
        # blocking only), but the outcome stays INCOMPLETE and nothing can ever acknowledge it.
        deep = json.dumps({"x": 1})
        for _ in range(evidence.NEST_MAX + 1):
            deep = json.dumps({"wrapped": deep})
        nested: object = 1
        for _ in range(evidence.DEPTH_MAX + 2):
            nested = [nested]
        # The depth check runs on a string before it is parsed, so the too-deep part is a nested JSON string here.
        for limit, junk in (("NEST_MAX", deep), ("DEPTH_MAX", json.dumps(nested))):
            with self.subTest(limit=limit):
                item = json.dumps({"junk": junk, "owner": owner_text(X)})  # owner is walked first (stack order)
                self.seed([slot(X, "a"), quarantine(item)], [])
                f = evidence.scan(item)
                self.assertEqual((f.incomplete.split(" ")[0], f.identities), (limit, (canon(X),)))
                out = self.written(None, code=4, quarantine=True, recover=k4m(item))
                self.assertIn("Outcome: INCOMPLETE/UNRECOVERABLE", out)
                doc = self.remote_doc()
                self.assertEqual(doc.lessons["a"].malformed, {canon(item): item})  # C-45 copy
                for lesson, kw in (("a", {}), (None, {"quarantine": True})):
                    self.assertIn("scan incomplete", self.refused(lesson, acknowledge=[k4m(item)], **kw))
                self.assertFalse(self.remote_view().claimable("a"))

    def test_c47_item_size_limit(self):
        limit, item = self.c47_items()[2]
        f = evidence.scan(item)
        self.assertTrue(f.evidence_bearing)
        self.assertTrue(f.incomplete.startswith("ITEM_CHARS_MAX"), f)

    def test_lesson_level_recover_creates_the_quarantine_record(self):
        # U109: the tip has no quarantine record; --recover of a lesson-level item creates a valid one.
        item = json.dumps(owner_text(X, [PUB(M)]))
        self.seed([record("a", owners=[owner(ident(3), facts=[REL])], malformed=[item])], [])
        self.assertIsNone(self.remote_doc().quarantine)
        out = self.written("a", recover=k4m(item))
        self.assertIn("Outcome: RECOVERED", out)
        doc = self.remote_doc()
        self.assertEqual(list(doc.quarantine.attributions.values()), [{"identity": X, "lesson_id": "a"}])
        self.assertEqual(doc.quarantine.malformed, {})
        self.assertEqual(self.remote_view().quarantine_open, [])  # an empty quarantine blocks nothing
        raw = [r for r in json.loads(self.remote_bytes()) if r.get("slot_id") == "lesson-quarantine"]
        self.assertEqual(set(raw[0]), {"slot_id", "kind", "malformed", "acks", "attributions"})
        self.written("a", owner=lessonrec.readable(X), published=str(M))
        self.written("a", acknowledge=[k4m(item)])
        a = self.remote_view().analyses["a"]
        self.assertEqual((a.open, a.state), ([], "published"))


# --- through main.py: argument guards and one real end-to-end run ----------------------------------------------------

class MainCommand(ResolveCase):
    """`python main.py --resolve-lesson ...`: no Telegram object, no posting path, only git."""

    def setUp(self):
        super().setUp()
        import main

        self.main = main

        def must_not_run(*a, **k):
            raise AssertionError("must not be called by --resolve-lesson")

        plan = type("Plan", (), {"lessons": {lesson: None for lesson in LESSONS}})()
        for patcher in (
            mock.patch("dotenv.load_dotenv", lambda *a, **k: None),
            mock.patch.object(main, "Telegram", must_not_run),
            mock.patch.object(main, "_execute", must_not_run),
            mock.patch.object(main, "_open_slot", must_not_run),
            mock.patch.object(main, "load_config", must_not_run),
            mock.patch.object(main.curriculum, "load", lambda path: plan),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_main(self, *argv, env=None):
        from io import StringIO
        from contextlib import redirect_stdout

        out = StringIO()
        with mock.patch.object(self.main.sys, "argv", ["main.py", *argv]), mock.patch.dict(os.environ, env or {}), \
                redirect_stdout(out):
            code = self.main.run()
        return code, out.getvalue()

    def test_stray_and_combined_options_refused(self):
        for argv in (["--owner", "abc"], ["--not-published"], ["--yes"], ["--quarantine"], ["--recover", "k"],
                     ["--acknowledge-conflict", "k"], ["--primary", "1"], ["--published", "5"], ["--confirm-not-published"]):
            with self.subTest(argv), self.assertLogs("autopost", "ERROR") as logs:
                self.assertEqual(self.run_main(*argv)[0], 2)
            self.assertIn("only works with --resolve-lesson", logs.output[0])
        for extra in (["--dry-run"], ["--pillar", "poll"], ["--slot", "am"], ["--force"], ["--start-here"], ["--publish"],
                      ["--ledger-report"], ["--curriculum-report"], ["--record-manual"], ["--no-send"]):
            with self.subTest(extra), self.assertLogs("autopost", "ERROR") as logs:
                self.assertEqual(self.run_main("--resolve-lesson", "x", "--owner", "a", "--not-published", *extra)[0], 2)
            self.assertTrue("cannot be combined" in logs.output[0] or "only works together with --start-here" in logs.output[0],
                            logs.output)

    def test_end_to_end_through_main(self):
        self.seed([record("x", owners=[owner(X1)]), slot(X1, "x")], [])
        env = {"LEDGER_PATH": os.path.join(self.laptop, "ledger.json")}
        before = self.tip()
        code, out = self.run_main("--resolve-lesson", "x", "--owner", X1[3][:8], "--not-published", env=env)
        self.assertEqual((code, self.tip()), (0, before), out)
        self.assertIn("Preview only", out)
        code, out = self.run_main("--resolve-lesson", "x", "--owner", X1[3][:8], "--not-published", "--yes", env=env)
        self.assertEqual(code, 0, out)
        self.assertNotEqual(self.tip(), before)
        self.assertTrue(self.remote_view().claimable("x"))
        # The quarantine form takes no lesson value.
        self.pull()
        code, out = self.run_main("--resolve-lesson", "--quarantine", "--acknowledge-conflict", key("K4m", "1" * 64), env=env)
        self.assertEqual(code, 2, out)
        self.assertIn("not an open quarantine key", out)


# --- U34: static source guard ----------------------------------------------------------------------------------------

class SourceGuardU34(unittest.TestCase):
    STORED = ("resolutions", "acks", "attributions")
    # Outside resolve.py these only copy entries already stored in a ledger copy (loading and merging).
    LOADERS = {("ledgerdoc.py", "quarantine_from_copy"), ("lessonrec.py", "from_copy"), ("lessonrec.py", "union")}

    def sources(self):
        for name in sorted(os.listdir(os.path.join(ROOT, "autopost"))):
            if name.endswith(".py"):
                yield name, ast.parse(read(os.path.join(ROOT, "autopost", name)).decode("utf-8"))
        yield "main.py", ast.parse(read(os.path.join(ROOT, "main.py")).decode("utf-8"))

    @staticmethod
    def functions(tree):
        """(function name, node) for every node, with the innermost enclosing function."""
        out = []

        def visit(node, fn):
            for child in ast.iter_child_nodes(node):
                inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
                out.append((inner, child))
                visit(child, inner)
        visit(tree, None)
        return out

    def test_stored_entries_written_only_by_resolve_or_copied_by_loaders(self):
        for name, tree in self.sources():
            if name == "resolve.py":
                continue
            for fn, node in self.functions(tree):
                written = None
                if isinstance(node, (ast.Assign, ast.AugAssign, ast.Delete)):
                    targets = node.targets if isinstance(node, (ast.Assign, ast.Delete)) else [node.target]
                    written = next((t.value.attr for t in targets if isinstance(t, ast.Subscript)
                                    and isinstance(t.value, ast.Attribute) and t.value.attr in self.STORED), None)
                elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and node.func.attr in ("setdefault", "update", "append", "add", "extend", "insert")
                      and isinstance(node.func.value, ast.Attribute) and node.func.value.attr in self.STORED):
                    written = node.func.value.attr
                if written:
                    self.assertIn((name, fn), self.LOADERS, f"{name}:{node.lineno} writes .{written} in {fn}")

    def test_new_entries_are_built_only_in_resolve(self):
        """No module but resolve.py builds a state resolution, an acknowledgement or an attribution."""
        state_kinds = {"published", "not_published", "confirmed_not_published"}
        for name, tree in self.sources():
            if name == "resolve.py":
                continue
            compared = {id(d) for n in ast.walk(tree) if isinstance(n, ast.Compare) for d in ast.walk(n)}
            for node in ast.walk(tree):
                if not isinstance(node, ast.Dict) or id(node) in compared:
                    continue
                keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
                kind = next((v.value for k, v in zip(node.keys, node.values)
                             if isinstance(k, ast.Constant) and k.value == "kind" and isinstance(v, ast.Constant)), None)
                where = f"{name}:{node.lineno}"
                self.assertFalse(kind in state_kinds and "by" not in keys, f"{where} builds a state resolution")
                self.assertFalse("key" in keys and keys <= {"key", "primary"}, f"{where} builds an acknowledgement")
                self.assertFalse(keys == {"identity", "lesson_id"}, f"{where} builds an attribution")

    def test_resolve_run_reached_only_from_the_resolve_lesson_option(self):
        tree = ast.parse(read(os.path.join(ROOT, "main.py")).decode("utf-8"))
        callers = sorted({fn for fn, node in self.functions(tree) if isinstance(node, ast.Call)
                          and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                          and node.func.value.id == "resolve" and node.func.attr in ("run", "plan_state", "plan_ack", "plan_recover")})
        self.assertEqual(callers, ["_resolve_lesson"])
        calls = [fn for fn, node in self.functions(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == "_resolve_lesson"]
        self.assertEqual(calls, ["run"])
        run_fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "run")
        guarded = [n for n in ast.walk(run_fn) if isinstance(n, ast.If)
                   and "args.resolve_lesson is not None" in ast.unparse(n.test) and "_resolve_lesson" in ast.unparse(n.body)]
        self.assertEqual(len(guarded), 1)
        for name, tree2 in self.sources():
            if name not in ("resolve.py", "main.py"):
                self.assertNotIn("resolve", {a.name.split(".")[-1] for n in ast.walk(tree2) if isinstance(n, ast.ImportFrom)
                                             for a in n.names}, name)

    def test_no_workflow_runs_resolve_lesson(self):
        folder = os.path.join(ROOT, ".github", "workflows")
        for name in os.listdir(folder):
            self.assertNotIn("resolve-lesson", read(os.path.join(folder, name)).decode("utf-8"), name)


if __name__ == "__main__":
    unittest.main()
