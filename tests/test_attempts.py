"""Slot-record attempt model (I1, prior, R1-R4), slot readers, history identity, alert reader (rev 5, S2, C-36, C-41)."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone

from autopost import history as H
from autopost import ledger as L
from autopost import ledgerdoc, runalert
from autopost import statefiles as S
from autopost.ledgerio import canon
from tests.lessonfix import PUB, ident, owner, record

NOW = datetime(2026, 12, 13, 13, 35, tzinfo=timezone.utc)  # 19:05 IST
SID = "2026-12-13-1900-IST"


def _read(path):
    with open(path, "rb") as fh:
        return fh.read()


def slot(status, attempts=1, run_id="555", updated="2026-12-13T19:10:00+05:30", **extra):
    return {"slot_id": SID, "date": "2026-12-13", "slot": "pm", "status": status, "attempts": attempts, "run_id": run_id,
            "started_at": "2026-12-13T19:05:00+05:30", "updated_at": updated, **extra}


class BeginAM1AM2U105(unittest.TestCase):
    def test_am1_retry_moves_every_attempt_field_to_prior(self):
        rec = slot(L.FAILED, reason="boom", lesson_id="p-x-01", page_url="u", checkpoint=True, alerted=True,
                   claim_token="a" * 32, send_started="t", resolved_as="not_published", resolved_by="manual")
        records = [rec]
        out = L.begin(records, SID, slot="pm", pillar="lesson", trigger=L.SCHEDULE, now=NOW, run_id="556")
        self.assertIs(out, rec)
        self.assertEqual((out["attempts"], out["status"], out["run_id"]), (2, L.STARTED, "556"))
        for gone in ("reason", "lesson_id", "page_url", "checkpoint", "alerted", "claim_token", "send_started", "resolved_as", "resolved_by"):
            self.assertNotIn(gone, out)
        snap = out["prior"][0]
        self.assertEqual((snap["attempt"], snap["claim_token"], snap["lesson_id"], snap["status"]), (1, "a" * 32, "p-x-01", L.FAILED))

    def test_u105_snapshot_rebuilds_the_identity(self):
        records = [slot(L.FAILED, claim_token="b" * 32, lesson_id="p-x-01")]
        out = L.begin(records, SID, slot="pm", pillar="lesson", trigger=L.MANUAL, now=NOW, run_id="600")
        snap = out["prior"][0]
        self.assertEqual([out["slot_id"], snap["run_id"], snap["attempt"], snap["claim_token"]], [SID, "555", 1, "b" * 32])

    def test_am2_publishing_or_published_is_never_reopened(self):
        for status in (L.PUBLISHING, L.PUBLISHED):
            with self.assertRaises(L.ReopenError):
                L.begin([slot(status)], SID, slot="pm", pillar="poll", trigger=L.MANUAL, now=NOW)
            records = [slot(status)]
            extra = L.begin(records, SID, slot="pm", pillar="poll", trigger=L.MANUAL, now=NOW, extra=True)
            self.assertEqual(extra["slot_id"], SID + "+2")
            self.assertEqual(records[0]["status"], status)

    def test_extra_counter_ignores_lesson_records(self):
        records = [slot(L.PUBLISHED), record("x"), {"slot_id": "lesson-quarantine", "kind": "lesson_quarantine", "malformed": [], "acks": [], "attributions": []}]
        extra = L.begin(records, SID, slot="pm", pillar="poll", trigger=L.MANUAL, now=NOW, extra=True)
        self.assertEqual(extra["slot_id"], SID + "+2")


class MergeAM3AM4(unittest.TestCase):
    def both(self, a, b):
        return S.merge_ledger([a], [b])[0], S.merge_ledger([b], [a])[0]

    def test_r1_published_wins(self):
        for w in self.both(slot(L.PUBLISHED, message_id=9), slot(L.STARTED, attempts=2, updated="2026-12-13T20:00:00+05:30")):
            self.assertEqual(w["status"], L.PUBLISHED)
            self.assertEqual(w["prior"][0]["attempt"], 2)

    def test_r2_higher_attempt_wins_and_keeps_the_lower_in_prior(self):
        for w in self.both(slot(L.FAILED, 1), slot(L.FAILED, 2, run_id="556")):
            self.assertEqual(w["attempts"], 2)
            self.assertEqual([p["attempt"] for p in w["prior"]], [1])

    def test_r3_same_run_newer_view_wins(self):
        remote = slot(L.PUBLISHING, checkpoint=True)
        local = slot(L.FAILED, updated="2026-12-13T19:20:00+05:30", checkpoint_unconfirmed=True, reason="Checkpoint not confirmed; nothing was sent")
        for w in self.both(remote, local):
            self.assertEqual(w["status"], L.FAILED)  # E2a
        resolved = slot(L.FAILED, resolved_as="not_published")
        newer = slot(L.PUBLISHING, updated="2026-12-13T21:00:00+05:30")
        for w in self.both(resolved, newer):
            self.assertEqual(w["resolved_as"], "not_published")

    def test_r3_send_started_view_is_never_downgraded(self):
        remote = slot(L.PUBLISHING)
        local = slot(L.PUBLISHING, send_started="2026-12-13T19:15:00+05:30", updated="2026-12-13T19:15:00+05:30")
        failed_before = slot(L.FAILED, updated="2026-12-13T19:30:00+05:30")
        for w in self.both(local, failed_before):
            self.assertEqual(w["status"], L.PUBLISHING)

    def test_r4_different_runs_same_attempt_by_rank(self):
        for w in self.both(slot(L.PUBLISHING, run_id="1"), slot(L.FAILED, run_id="2", updated="2026-12-13T23:00:00+05:30")):
            self.assertEqual(w["status"], L.PUBLISHING)

    def test_am4_hand_made_i1_violation_is_kept_and_flagged(self):
        old = slot(L.PUBLISHED, 1, message_id=4)
        later = slot(L.FAILED, 2, run_id="556")
        merged = S.merge_ledger([later], [old])
        self.assertEqual(merged[0]["status"], L.PUBLISHED)
        self.assertIn("published attempt 1 is older than attempt 2", L.report(merged, NOW))


class SlotReadersR7u(unittest.TestCase):
    def setUp(self):
        self.lesson = record("x", owners=[owner(ident(1), facts=[PUB(3)])])
        self.lesson["run_id"] = "555"
        self.lesson["date"] = "2026-12-13"
        self.lesson["slot"] = "pm"
        self.quarantine = {"slot_id": "lesson-quarantine", "kind": "lesson_quarantine", "malformed": ["42"], "acks": [], "attributions": []}

    def test_lesson_and_quarantine_records_are_never_slots(self):
        records = [self.lesson, self.quarantine]
        self.assertIsNone(L.find(records, "lesson:x"))
        self.assertTrue(L.decide(records, SID, trigger=L.MANUAL, now=NOW).run)
        self.assertEqual(L.find_missed(records, NOW), [])
        self.assertIn("No slots", L.report(records, NOW))

    def test_find_missed_keeps_lesson_records_and_their_order(self):
        records = [self.lesson, slot(L.PUBLISHED, run_id="1") | {"slot_id": "2026-12-11-1900-IST", "date": "2026-12-11"}, self.quarantine]
        L.find_missed(records, NOW)
        self.assertIn(self.lesson, records)
        self.assertIn(self.quarantine, records)
        self.assertLess(records.index(self.lesson), records.index(self.quarantine))

    def test_save_keeps_every_lesson_record_and_writes_lf_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.json")
            slots = [{"slot_id": f"2026-01-01-1000-IST+{i:03d}", "date": "2026-01-01", "slot": "am", "status": "failed"} for i in range(450)]
            L.save(path, [record(f"l{i}") for i in range(74)] + slots + [self.quarantine])
            data = _read(path)
            self.assertNotIn(b"\r", data)
            loaded = L.load(path)
            self.assertEqual(len(L.slot_records(loaded)), 400)
            self.assertEqual(len([r for r in loaded if str(r.get("slot_id")).startswith("lesson:")]), 74)
            self.assertEqual(loaded[-1]["slot_id"], "lesson-quarantine")
            L.save(path, loaded)
            self.assertEqual(_read(path), data)


class AlertReaderU103(unittest.TestCase):
    def note(self, text, run_id="555"):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ledger.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
            return runalert.ledger_note(path, run_id)

    def test_duplicated_or_lesson_like_elements_are_skipped(self):
        normal = '{"slot_id": "2026-12-13-1900-IST", "run_id": "555", "status": "skipped"}'
        hidden = [
            '{"slot_id": "lesson:x", "slot_id": "2026-12-13-1000-IST", "run_id": "555", "status": "publishing"}',
            '{"slot_id": "2026-12-13-1000-IST", "slot_id": "lesson:x", "run_id": "555", "status": "publishing"}',
            '{"slot_id": "d", "slot_id": "d", "run_id": "555", "status": "publishing"}',
            '{"slot_id": "d", "kind": "lesson_claim", "kind": "x", "run_id": "555", "status": "publishing"}',
            '{"slot_id": "d", "run_id": "1", "run_id": "555", "status": "publishing"}',
            '{"slot_id": "d", "run_id": "555", "run_id": "555", "status": "publishing"}',
            '{"slot_id": "lesson-quarantine", "run_id": "555", "status": "publishing"}',
            '{"slot_id": 5, "run_id": "555", "status": "publishing"}',
            '{"slot_id": "d", "kind": 5, "run_id": "555", "status": "publishing"}',
            '{"slot_id": "d", "kind": "lesson_quarantine", "run_id": "555", "status": "publishing"}',
        ]
        for element in hidden:
            note = self.note(f"[{element}, {normal}]")
            self.assertIn("skipped, nothing was published", note, element)
            self.assertNotIn("may or may not", note, element)
            self.assertEqual(self.note(f"[{element}]"), runalert.NO_RECORD, element)


class HistoryIdentityS2(unittest.TestCase):
    def entry(self, **kw):
        base = {"date": "2027-01-05", "slot": "am", "pillar": "lesson", "headline": "H", "status": "published"}
        base.update(kw)
        return base

    def test_same_message_collapses_and_different_messages_never_merge(self):
        a = self.entry(lesson_id="p-x-01", message_id=5, entry_id="s/1/1/published")
        b = self.entry(lesson_id="p-x-01", message_id=5, resolved="manual", entry_id="s/1/1/published")
        self.assertEqual(len(S.merge_history([a], [b])), 1)
        c = self.entry(lesson_id="p-x-01", message_id=6)
        self.assertEqual(len(S.merge_history([a], [c])), 2)

    def test_entry_ids_keep_attempts_apart(self):
        a = self.entry(status="skipped", entry_id="s/1/1/skipped")
        b = self.entry(status="skipped", entry_id="s/2/2/skipped")
        self.assertEqual(len(S.merge_history([a], [b])), 2)
        self.assertEqual(len(S.merge_history([a], [dict(a)])), 1)

    def test_lesson_entries_are_never_trimmed(self):
        lessons = [self.entry(lesson_id=f"l{i}", date="2020-01-01", headline=f"L{i}") for i in range(10)]
        plain = [self.entry(headline=f"p{i}", date=f"2026-{1 + i // 28 % 12:02d}-{1 + i % 28:02d}") for i in range(H.HISTORY_LIMIT + 30)]
        merged = S.merge_history(lessons, plain)
        self.assertEqual(len([e for e in merged if e.get("lesson_id")]), 10)
        self.assertEqual(len([e for e in merged if not e.get("lesson_id")]), H.HISTORY_LIMIT)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "h.json")
            H.save_history(path, lessons + plain)
            self.assertEqual(len(H.load_history(path)), H.HISTORY_LIMIT + 10)


if __name__ == "__main__":
    unittest.main()
