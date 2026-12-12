"""P1.2b PRACTICE: recaps linked to published lessons, the practice challenge, the quiz, repetition control,
saturation and avoidance, keyword fixes, persistence and the send-path guards. Everything is offline: fake model
clients, a fake Telegram and temporary state files."""
import ast
import inspect
import json
import os
import random
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import mock

import main
from autopost import cheatsheet, curriculum as C, history as H, practice, statefiles
from autopost import ledger as L
from autopost.approval import Decision
from autopost.cheatsheet import CheatSheetDraft, draft_cheatsheet
from autopost.config import Config
from autopost.pillars import PILLARS
from autopost.poll import QUIZ, SURVEY, PollDraft, choose_kind, draft_poll, recent_posts
from autopost.publisher import PublishError
from tests.test_drafter import FakeClient as DrafterClient, make_reply as post_reply, SOURCE
from tests.test_cheatsheet import FakeClient
from tests.test_ledger import FakeTelegram

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CUR = C.load(os.path.join(ROOT, "curriculum.json"))
NOW = datetime(2026, 12, 13, 4, 35, tzinfo=timezone.utc)  # Sunday 10:05 IST
TODAY = NOW.date()


def day(offset: int) -> str:
    return (TODAY - timedelta(days=offset)).isoformat()


def lesson(lid, offset=2, status="published", mid=None, **extra):
    track = CUR.get_series(CUR.lessons[lid].series).track if lid in CUR.lessons else "learn"
    entry = {"date": day(offset), "slot": "am", "pillar": "lesson" if track == "learn" else "build",
             "headline": f"Lesson {lid}", "urls": [], "status": status, "lesson_id": lid,
             "notes": [f"{lid} teaches tokens and the context window", f"{lid} second point"]}
    if status == "published":
        entry["message_id"] = mid or (100 + abs(hash(lid)) % 800)
    entry.update(extra)
    return entry


def post(headline, offset=1, pillar="workflows", **extra):
    entry = {"date": day(offset), "slot": "mid", "pillar": pillar, "headline": headline, "urls": [],
             "status": "published", "notes": [f"{headline} point one", f"{headline} point two"]}
    entry.update(extra)
    return entry


def recap(pillar, covers, offset=3, status="published", theme=None, **extra):
    entry = {"date": day(offset), "slot": "pm", "pillar": pillar, "headline": f"{pillar} set {offset}", "urls": [],
             "status": status, "covers": covers}
    if theme is not None:
        entry["theme"] = theme
    entry.update(extra)
    return entry


def ctx(history, records=()):
    return practice.build(CUR, history, list(records), NOW)


def card(n):
    return {"title": f"Idea {n}: tokens", "highlight": ["tokens"], "subtitle": "One line to remember.",
            "points": [{"head": f"Point {i}", "body": "A short plain sentence.", "icon": "bolt"} for i in range(3)],
            "code": []}


def album_reply(cards=4, **extra):
    data = {"emoji": "🧠", "headline": "Study notes: tokens and prompts", "intro": "A short recap of the week.",
            "cards": [card(n) for n in range(1, cards + 1)], "hashtags": ["#AIAgents", "#LLM"]}
    data.update(extra)
    return json.dumps(data)


CHALLENGE = {"lesson": "zero-01", "task": "Count the tokens in one of your own prompts",
             "steps": ["Paste a prompt into a tokenizer tool"], "expected": "You see the token count of your prompt"}

WEEK = [lesson("zero-01", 3), lesson("zero-02", 2), post("Agent loop guards", 1), post("RAG evaluation layers", 4)]


class FastAlbums(unittest.TestCase):
    """Album drafting without drawing images or a PDF."""

    def setUp(self):
        for patcher in (mock.patch.object(cheatsheet, "render_card", lambda *a, **k: b"png"),
                        mock.patch.object(cheatsheet, "build_pdf", lambda *a, **k: b"%PDF")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def draft(self, key, client, history=WEEK, context="build"):
        context = ctx(history) if context == "build" else context
        return draft_cheatsheet(client, model="m", handle="@AgenticAIGenAI", pillar=PILLARS[key], history=history,
                                now=NOW, practice_ctx=context)


# ---- 1, 2, 3, 13: what counts as a published lesson ------------------------------------------------------------------

class PublishedOnly(unittest.TestCase):
    def test_a_published_known_recent_lesson_is_linkable(self):
        c = ctx(WEEK)
        self.assertEqual(c.published, {"zero-01", "zero-02"})
        self.assertTrue(practice.is_linkable(WEEK[0], c))

    def test_skipped_failed_draft_missing_status_and_unknown_lessons_are_not(self):
        history = [lesson("zero-01", status="skipped"), lesson("zero-02", status="failed"),
                   lesson("zero-03", status="draft"), {**lesson("zero-04"), "status": None},
                   {k: v for k, v in lesson("zero-05").items() if k != "status"}, lesson("not-a-lesson")]
        c = ctx(history)
        self.assertEqual(c.published, frozenset())
        self.assertEqual(practice.recap_history(history, c), [])

    def test_expired_and_uncertain_lessons_in_the_ledger_are_not(self):
        records = [
            {"slot_id": "2026-12-11-1000-IST", "status": L.EXPIRED, "lesson_id": "zero-03", "date": day(2)},
            {"slot_id": "2026-12-12-1000-IST", "status": L.PUBLISHING, "lesson_id": "zero-04", "date": day(1)},
        ]
        c = ctx([], records)
        self.assertNotIn("zero-03", c.published)
        self.assertNotIn("zero-04", c.published)

    def test_a_ledger_published_lesson_counts_but_needs_its_history_entry_to_be_used(self):
        records = [{"slot_id": "2026-12-11-1000-IST", "status": L.PUBLISHED, "lesson_id": "zero-03", "message_id": 7}]
        c = ctx([], records)
        self.assertIn("zero-03", c.published)
        self.assertEqual(practice.linked_lessons(c, []), [])

    def test_a_publishing_ledger_record_blocks_a_history_entry_that_is_not_published(self):
        records = [{"slot_id": "2026-12-12-1000-IST", "status": L.PUBLISHING, "lesson_id": "zero-02"}]
        history = [lesson("zero-02", status="skipped")]
        self.assertEqual(practice.recap_history(history, ctx(history, records)), [])

    def test_without_a_context_no_lesson_entry_is_used_and_other_posts_are(self):
        kept = practice.recap_history(WEEK, None)
        self.assertEqual([e["headline"] for e in kept], ["Agent loop guards", "RAG evaluation layers"])

    def test_recent_posts_never_assumes_a_lesson_is_published(self):
        bare = {k: v for k, v in lesson("zero-01").items() if k != "status"}
        legacy = {k: v for k, v in post("Old post").items() if k != "status"}
        names = [e["headline"] for e in recent_posts([bare, legacy], NOW, 14)]
        self.assertEqual(names, ["Old post"])  # unchanged for non-lesson posts

    def test_malformed_history_and_records_are_skipped(self):
        history = ["junk", 5, None, {"pillar": "studynotes", "status": "published", "covers": "zero-01", "theme": 3,
                                     "date": "garbage"}, lesson("zero-01"), recap("cheatsheet", [1, None, "zero-01"])]
        c = ctx(history, ["junk", {"slot_id": 5}])
        self.assertEqual(c.published, {"zero-01"})
        self.assertEqual(c.practised, {"zero-01": 1})
        self.assertEqual(c.themes_used, {"studynotes": frozenset(), "interview": frozenset()})
        kept = practice.recap_history(history, c)  # non-dict items are dropped; dict entries stay as before
        self.assertEqual([e.get("lesson_id") or e["pillar"] for e in kept], ["studynotes", "zero-01", "cheatsheet"])


class CoversValidation(unittest.TestCase):
    def setUp(self):
        self.c = ctx(WEEK)
        self.linked = practice.linked_lessons(self.c, WEEK)

    def test_valid_covers_pass(self):
        self.assertEqual(practice.check_links(self.c, "cheatsheet", self.linked, ["zero-01", "zero-02"]), ([], []))

    def test_an_id_outside_the_material_is_a_hard_issue(self):
        for bad in ("zero-03", "not-a-lesson", "ZERO-01"):
            hard, _ = practice.check_links(self.c, "cheatsheet", self.linked, ["zero-01", bad])
            self.assertTrue(hard and bad in hard[0], bad)

    def test_without_material_any_id_is_a_hard_issue(self):
        hard, _ = practice.check_links(None, "cheatsheet", [], ["zero-01"])
        self.assertIn("empty covers", hard[0])

    def test_theme_rules(self):
        self.assertTrue(practice.check_links(self.c, "studynotes", self.linked, ["zero-02"], "zero-01")[0])  # not in covers
        self.assertTrue(practice.check_links(self.c, "cheatsheet", self.linked, ["zero-01"], "zero-01")[0])  # no theme here
        self.assertEqual(practice.check_links(self.c, "studynotes", self.linked, ["zero-01"], "zero-01")[0], [])

    def test_parse_errors(self):
        for data in ({"covers": "zero-01"}, {"covers": [1]}, {"covers": {"a": 1}}):
            with self.assertRaises(ValueError):
                practice.parse_covers(data)
        self.assertEqual(practice.parse_covers({}), [])
        self.assertEqual(practice.parse_covers({"covers": ["zero-01", "zero-01", " "]}), ["zero-01"])
        with self.assertRaises(ValueError):
            practice.parse_theme({"theme": ["zero-01"]})
        with self.assertRaises(ValueError):
            practice.parse_challenge({"challenge": "do it"})


# ---- 4, 5, 6, 8: the album recaps ----------------------------------------------------------------------------------

class CheatSheetLinking(FastAlbums):
    def test_the_prompt_names_lessons_and_the_draft_records_covers(self):
        client = FakeClient([album_reply(headline="Cheat sheet: tokens and prompts", covers=["zero-01", "zero-02"])])
        draft = self.draft("cheatsheet", client, WEEK + [post("Fourth post", 2)])
        prompt = client.calls[0][0]["content"]
        self.assertIn("- [zero-01] Lesson zero-01:", prompt)
        self.assertIn("CURRICULUM LESSONS IN THE MATERIAL", prompt)
        self.assertEqual((draft.covers, draft.theme), (("zero-01", "zero-02"), ""))

    def test_an_unpublished_id_is_redrafted(self):
        client = FakeClient([album_reply(covers=["zero-03"]), album_reply(covers=["zero-01"])])
        draft = self.draft("cheatsheet", client, WEEK + [post("Fourth post", 2)])
        self.assertEqual(len(client.calls), 2)
        self.assertIn("zero-03", client.calls[1][-1]["content"])
        self.assertEqual(draft.covers, ("zero-01",))

    def test_three_bad_covers_fail_the_slot_with_no_unlinked_fallback(self):
        client = FakeClient([album_reply(covers=["rag-01"])] * 3)
        with self.assertRaises(main.DraftError):
            self.draft("cheatsheet", client, WEEK + [post("Fourth post", 2)])
        self.assertEqual(len(client.calls), 3)  # redrafted twice, as the hard check asks, then nothing is drafted

    def test_a_set_that_fails_its_own_checks_still_fails(self):
        too_few = album_reply(cards=2, covers=["rag-01"])
        with self.assertRaises(main.DraftError):
            self.draft("cheatsheet", FakeClient([too_few] * 3), WEEK + [post("Fourth post", 2)])

    def test_without_linked_lessons_practice_fields_are_ignored(self):
        history = [post(f"Post {n}", n) for n in range(1, 5)]
        client = FakeClient([album_reply(covers="zero-01", theme=["x"], challenge="do it")])
        draft = self.draft("cheatsheet", client, history)
        self.assertEqual(len(client.calls), 1)  # exactly as before P1.2b: the extra keys mean nothing
        self.assertEqual((draft.covers, draft.theme), ((), ""))

    def test_without_lessons_the_prompt_is_as_before(self):
        history = [post(f"Post {n}", n) for n in range(1, 5)]
        client = FakeClient([album_reply()])
        draft = self.draft("cheatsheet", client, history)
        self.assertNotIn("CURRICULUM", client.calls[0][0]["content"])
        self.assertEqual(draft.covers, ())


class StudyNotesChallenge(FastAlbums):
    def test_notes_that_cover_lessons_end_with_a_grounded_challenge_card(self):
        client = FakeClient([album_reply(covers=["zero-01"], theme="zero-01", challenge=CHALLENGE)])
        draft = self.draft("studynotes", client)
        last = draft.cards[-1]
        self.assertEqual(last.title, practice.CHALLENGE_TITLE)
        self.assertEqual(last.subtitle, CHALLENGE["task"])
        self.assertEqual([p.head for p in last.points], ["Step 1", "Expected result", "Based on"])
        series = CUR.get_series("zero")
        self.assertEqual(last.points[-1].body, f"{CUR.lessons['zero-01'].title} (LEARN part 1/{series.parts}, {series.title})")
        self.assertEqual(len(draft.cards), 5)
        self.assertIn(practice.CHALLENGE_TITLE, draft.text)
        self.assertEqual((draft.covers, draft.theme), (("zero-01",), "zero-01"))

    def test_a_missing_or_foreign_challenge_is_redrafted(self):
        foreign = dict(CHALLENGE, lesson="zero-02")
        client = FakeClient([album_reply(covers=["zero-01"], theme="zero-01"),
                             album_reply(covers=["zero-01"], theme="zero-01", challenge=foreign),
                             album_reply(covers=["zero-01"], theme="zero-01", challenge=CHALLENGE)])
        draft = self.draft("studynotes", client)
        self.assertEqual(len(client.calls), 3)
        self.assertIn("add the practice challenge", client.calls[1][-1]["content"])
        self.assertIn("must be one of covers", client.calls[2][-1]["content"])
        self.assertEqual(draft.cards[-1].title, practice.CHALLENGE_TITLE)

    def test_challenge_limits_and_grounding(self):
        c = ctx(WEEK)
        linked = practice.linked_lessons(c, WEEK)
        long = practice.Challenge("zero-01", "x" * 120, ("a",), "b")
        hard, _ = practice.check_challenge(c, "studynotes", linked, ["zero-01"], long)
        self.assertTrue(any("100" in h for h in hard))
        steps = practice.Challenge("zero-01", "Task", ("a", "b", "c"), "b")
        self.assertTrue(any("1 or 2" in h for h in practice.check_challenge(c, "studynotes", linked, ["zero-01"], steps)[0]))
        off_topic = practice.Challenge("zero-01", "Bake a cake", ("Preheat the oven",), "A cake")
        hard, soft = practice.check_challenge(c, "studynotes", linked, ["zero-01"], off_topic)
        self.assertEqual(hard, [])
        self.assertTrue(soft and "zero-01" in soft[0])
        self.assertTrue(practice.check_challenge(c, "cheatsheet", linked, [], off_topic)[0])  # only study notes

    def test_a_build_step_can_be_covered_and_challenged(self):
        history = [lesson("p-research-01", 2), post("Agent loop guards", 1), post("RAG eval", 3), post("MCP tools", 4)]
        challenge = {"lesson": "p-research-01", "task": "Print the token usage of one model call",
                     "steps": ["Run the script with your own prompt"], "expected": "The answer and its token usage"}
        client = FakeClient([album_reply(covers=["p-research-01"], theme="p-research-01", challenge=challenge)])
        draft = self.draft("studynotes", client, history)
        self.assertIn("(BUILD part 1/", draft.cards[-1].points[-1].body)
        self.assertEqual(draft.covers, ("p-research-01",))


class InterviewTheme(FastAlbums):
    def test_a_lesson_is_the_main_theme_of_one_interview_set_ever(self):
        old = recap("interview", ["zero-01"], offset=90, theme="zero-01")  # long outside every window
        history = [old] + WEEK
        client = FakeClient([album_reply(3, covers=["zero-01"], theme="zero-01"),
                             album_reply(3, covers=["zero-01", "zero-02"], theme="zero-02")])
        draft = self.draft("interview", client, history)
        self.assertIn("already the main theme of a interview set", client.calls[0][0]["content"])
        self.assertIn("Suggested theme: zero-02", client.calls[0][0]["content"])
        self.assertIn("already the main theme", client.calls[1][-1]["content"])
        self.assertEqual(draft.theme, "zero-02")

    def test_the_limits_are_per_kind(self):
        history = [recap("interview", ["zero-01"], offset=30, theme="zero-01")] + WEEK
        client = FakeClient([album_reply(covers=["zero-01"], theme="zero-01", challenge=CHALLENGE)])
        self.assertEqual(self.draft("studynotes", client, history).theme, "zero-01")

    def test_a_skipped_set_does_not_use_up_the_theme(self):
        history = [recap("interview", ["zero-01"], offset=30, status="skipped", theme="zero-01")] + WEEK
        self.assertNotIn("zero-01", ctx(history).themes_used["interview"])


# ---- 7: the weekly quiz ----------------------------------------------------------------------------------------------

def quiz_reply(covers=None, question="What does an LLM predict at each step?"):
    data = {"question": question, "options": ["The next token", "A full page", "A database row", "An image"],
            "correct": 0, "explanation": "An LLM writes text one token at a time."}
    if covers is not None:
        data["covers"] = covers
    return json.dumps(data)


class QuizFromPublishedLessons(unittest.TestCase):
    def run_quiz(self, client, history=WEEK, context="build"):
        context = ctx(history) if context == "build" else context
        return draft_poll(client, model="m", history=history, now=NOW, kind=QUIZ, rng=random.Random(1),
                          practice_ctx=context)

    def test_the_quiz_names_its_lessons_and_records_covers(self):
        client = FakeClient([quiz_reply(["zero-01"])])
        quiz = self.run_quiz(client)
        self.assertIn("[zero-01]", client.calls[0][0]["content"])
        self.assertIn("CURRICULUM LESSONS THIS WEEK", client.calls[0][0]["content"])
        self.assertEqual((quiz.kind, quiz.covers), (QUIZ, ("zero-01",)))

    def test_an_unpublished_lesson_in_covers_is_redrafted(self):
        client = FakeClient([quiz_reply(["zero-09"]), quiz_reply(["zero-02"])])
        self.assertEqual(self.run_quiz(client).covers, ("zero-02",))
        self.assertEqual(len(client.calls), 2)

    def test_skipped_lessons_never_reach_the_quiz(self):
        history = [lesson("zero-01", status="skipped"), post("Agent loop guards"), post("RAG eval", 2)]
        client = FakeClient([quiz_reply([])])
        self.run_quiz(client, history)
        self.assertNotIn("zero-01", client.calls[0][0]["content"])

    def test_a_survey_has_no_covers_and_the_alternation_is_unchanged(self):
        client = FakeClient([json.dumps({"question": "Which framework do you use?", "options": ["A", "B", "C", "D"]})])
        survey = draft_poll(client, model="m", history=WEEK, now=NOW, kind=SURVEY, practice_ctx=ctx(WEEK))
        self.assertEqual(survey.covers, ())
        self.assertEqual(choose_kind(WEEK + [{"pillar": "poll", "status": "published", "kind": SURVEY}], NOW), QUIZ)


# ---- 9, 10, 11, 12: repetition control ------------------------------------------------------------------------------

class Repetition(unittest.TestCase):
    def test_only_lessons_from_the_last_14_days_are_used(self):
        history = [lesson("zero-01", 14), lesson("zero-02", 15), lesson("zero-03", 0)]
        c = ctx(history)
        self.assertEqual([e["lesson_id"] for e in practice.recap_history(history, c)], ["zero-01", "zero-03"])

    def test_practised_counts_only_published_recaps_in_the_window(self):
        history = WEEK + [recap("cheatsheet", ["zero-01"], 3), recap("poll", ["zero-01"], 10),
                          recap("studynotes", ["zero-01"], 20), recap("interview", ["zero-02"], 2, status="skipped"),
                          recap("lesson", ["zero-02"], 2)]
        self.assertEqual(ctx(history).practised, {"zero-01": 2})

    def test_unpractised_lessons_are_preferred(self):
        history = WEEK + [recap("cheatsheet", ["zero-01"], 3)]
        c = ctx(history)
        linked = practice.linked_lessons(c, WEEK)
        _, soft = practice.check_links(c, "cheatsheet", linked, ["zero-01"])
        self.assertIn("zero-02", soft[0])
        self.assertEqual(practice.check_links(c, "cheatsheet", linked, ["zero-02"])[1], [])
        self.assertIn("[not yet practised]", practice.prompt_block(c, "cheatsheet", linked))

    def test_the_suggested_theme_is_deterministic(self):
        history = WEEK + [recap("studynotes", ["zero-01"], 1)]
        c = ctx(history)
        linked = practice.linked_lessons(c, WEEK)
        self.assertEqual(practice.suggested_theme(c, "studynotes", linked), "zero-02")  # least practised
        again = ctx(json.loads(json.dumps(history)))
        self.assertEqual(again, c)
        self.assertEqual(practice.prompt_block(again, "studynotes", linked), practice.prompt_block(c, "studynotes", linked))
        tie = ctx(WEEK)  # both unpractised: the older one (zero-01, 3 days ago) comes first
        self.assertEqual(practice.suggested_theme(tie, "interview", practice.linked_lessons(tie, WEEK)), "zero-01")
        used = ctx(WEEK + [recap("studynotes", ["zero-01", "zero-02"], 40, theme="zero-01"),
                           recap("studynotes", ["zero-02"], 50, theme="zero-02")])
        self.assertEqual(practice.suggested_theme(used, "studynotes", practice.linked_lessons(used, WEEK)), "")

    def test_a_themed_recap_older_than_history_limit_still_blocks(self):
        history = [recap("studynotes", ["zero-01"], 400, theme="zero-01")]
        history += [post(f"Filler {n}", 1) for n in range(H.HISTORY_LIMIT + 20)]
        kept = H.trimmed(history)
        self.assertEqual(kept[0]["theme"], "zero-01")
        self.assertEqual(len(kept), H.HISTORY_LIMIT + 1)
        self.assertIn("zero-01", ctx(kept).themes_used["studynotes"])
        merged = statefiles.merge_history(history, [])
        self.assertEqual(merged[0]["theme"], "zero-01")


# ---- 14, 15, 16: through main._execute (approval, checkpoint, ledger, duplicates) ---------------------------------------

class UncertainDraft(CheatSheetDraft):
    def send(self, tg, chat_id, reply_markup=None):
        if reply_markup is not None or chat_id != "@chan":
            return super().send(tg, chat_id, reply_markup)
        error = PublishError("Telegram sendMediaGroup was rate limited (HTTP 429)")
        error.uncertain = True
        raise error


class RefusedDraft(CheatSheetDraft):
    def send(self, tg, chat_id, reply_markup=None):
        if reply_markup is not None or chat_id != "@chan":
            return super().send(tg, chat_id, reply_markup)
        raise PublishError("Telegram sendMediaGroup error 400: Bad Request")


class AlbumTelegram(FakeTelegram):
    def send_media_group(self, chat_id, images, caption):
        self.sent.append(("album", chat_id, caption, False))
        return 55

    def send_document(self, chat_id, data, name, caption):
        self.sent.append(("document", chat_id, name, False))
        return 56


class RecapFlow(unittest.TestCase):
    """A real slot (ledger, approval, checkpoint, send, history) with a recap draft that covers lessons."""

    SID = "2026-12-13-1000-IST"

    def setUp(self):
        FakeTelegram.instances = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.history_path = os.path.join(self.tmp.name, "history.json")
        self.ledger_path = os.path.join(self.tmp.name, "ledger.json")
        H.save_history(self.history_path, WEEK)
        self.config = Config(
            anthropic_api_key="k", tavily_api_keys=("t",), telegram_bot_token="bot", telegram_channel_id="@chan",
            model="m", channel_handle="@chan", history_path=self.history_path, require_approval=True,
            admin_chat_id="42", approval_timeout_min=60,
        )
        self.draft_cls = CheatSheetDraft
        self.decision = Decision.APPROVED
        self.events = []
        self.contexts = []
        env = {"LEDGER_PATH": self.ledger_path, "SUBSCRIBERS_PATH": os.path.join(self.tmp.name, "subscribers.csv"),
               "GITHUB_EVENT_NAME": "schedule", "GITHUB_RUN_ID": "777", "INSTAGRAM_KIT": "off", "SHARING_KIT": "off"}
        for patcher in (
            mock.patch.dict(os.environ, env),
            mock.patch.object(main, "Telegram", AlbumTelegram),
            mock.patch.object(main.anthropic, "Anthropic", lambda **kw: object()),
            mock.patch.object(main, "draft_cheatsheet", self.fake_cheatsheet),
            mock.patch.object(main, "week_lessons", lambda history, now, days=7: [{"x": n} for n in range(10)]),
            mock.patch.object(main, "review", self.fake_review),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_cheatsheet(self, client, *, model, handle, pillar, history, now, practice_ctx=None):
        self.contexts.append(practice_ctx)
        return self.draft_cls(text="Cheat sheet", headline="Cheat sheet: week 50", cards=(),
                              images=(b"a", b"b"), covers=("zero-01", "zero-02"))

    def fake_review(self, tg, admin_chat_id, draft, regenerate, **kwargs):
        self.events.append(("review", L.load(self.ledger_path)[-1]["status"]))
        return self.decision, draft

    def run_slot(self, now=NOW, force=False):
        tracker = main._open_slot(self.config, now, "am", PILLARS["cheatsheet"], force)
        if tracker is None:
            return None
        try:
            main._execute(self.config, False, now, "am", PILLARS["cheatsheet"], tracker)
        except main.RunFailed as exc:
            self.events.append(("failed", str(exc)))
        return tracker

    def history(self):
        return H.load_history(self.history_path)

    def channel(self):
        return [item for item in FakeTelegram.all_sent() if item[1] == "@chan"]

    def test_a_published_recap_records_covers_after_approval_and_the_checkpoint(self):
        self.run_slot()
        self.assertEqual(self.events, [("review", L.AWAITING)])
        self.assertIsNotNone(self.contexts[0])
        self.assertEqual(self.contexts[0].published, {"zero-01", "zero-02"})
        entry = self.history()[-1]
        self.assertEqual((entry["status"], entry["covers"], entry["message_id"]), ("published", ["zero-01", "zero-02"], 55))
        self.assertEqual(L.load(self.ledger_path)[-1]["status"], L.PUBLISHED)
        notes = [item[2] for item in FakeTelegram.all_sent() if item[1] == "42"]
        self.assertTrue(any("covers zero-01, zero-02" in n for n in notes))
        self.assertEqual(ctx(self.history()).practised, {"zero-01": 1, "zero-02": 1})

    def test_the_backup_run_and_a_restart_post_nothing_more(self):
        self.run_slot()
        before = len(self.channel())
        self.assertIsNone(self.run_slot(NOW + timedelta(minutes=40)))  # backup cron
        self.assertIsNone(self.run_slot(NOW + timedelta(minutes=41)))  # a restart of the same slot
        self.assertEqual(len(self.channel()), before)
        self.assertEqual(len([e for e in self.history() if e.get("covers")]), 1)

    def test_skipped_and_expired_recaps_do_not_count(self):
        for decision, status in ((Decision.SKIPPED, L.SKIPPED), (Decision.EXPIRED, L.EXPIRED)):
            with self.subTest(decision):
                self.setUp()
                self.decision = decision
                self.run_slot()
                self.assertEqual(self.channel(), [])
                self.assertEqual(L.load(self.ledger_path)[-1]["status"], status)
                self.assertEqual(ctx(self.history()).practised, {})

    def test_an_uncertain_send_is_not_counted_and_blocks_later_runs(self):
        self.draft_cls = UncertainDraft
        self.run_slot()
        self.assertEqual(L.load(self.ledger_path)[-1]["status"], L.PUBLISHING)
        self.assertFalse(any(e.get("covers") for e in self.history()))
        self.assertEqual(ctx(self.history()).practised, {})
        self.assertIsNone(self.run_slot(NOW + timedelta(minutes=40)))  # the backup run sends nothing

    def test_a_definite_refusal_is_failed_and_not_counted(self):
        self.draft_cls = RefusedDraft
        self.run_slot()
        self.assertEqual(L.load(self.ledger_path)[-1]["status"], L.FAILED)
        self.assertFalse(any(e.get("covers") for e in self.history()))

    def test_no_send_without_approval(self):
        self.decision = Decision.EXPIRED
        self.run_slot()
        self.assertEqual(self.channel(), [])


class QuizFlow(unittest.TestCase):
    """A quiz with covers through the real slot flow is recorded like any poll, plus covers."""

    def test_a_published_quiz_records_covers(self):
        with tempfile.TemporaryDirectory() as tmp:
            FakeTelegram.instances = []
            history_path = os.path.join(tmp, "history.json")
            H.save_history(history_path, WEEK)
            config = Config(anthropic_api_key="k", tavily_api_keys=("t",), telegram_bot_token="bot",
                            telegram_channel_id="@chan", model="m", channel_handle="@chan", history_path=history_path,
                            require_approval=True, admin_chat_id="42", approval_timeout_min=60)
            quiz = PollDraft("What does an LLM predict?", ("Next token", "A page", "A row", "An image"), QUIZ, 0,
                             "One token at a time.", ("zero-01",))
            env = {"LEDGER_PATH": os.path.join(tmp, "ledger.json"), "SUBSCRIBERS_PATH": os.path.join(tmp, "s.csv"),
                   "GITHUB_EVENT_NAME": "schedule", "GITHUB_RUN_ID": "9", "INSTAGRAM_KIT": "off", "SHARING_KIT": "off"}
            now = datetime(2026, 12, 13, 13, 35, tzinfo=timezone.utc)
            with mock.patch.dict(os.environ, env), mock.patch.object(main, "Telegram", FakeTelegram), \
                    mock.patch.object(main.anthropic, "Anthropic", lambda **kw: object()), \
                    mock.patch.object(main, "draft_poll", lambda *a, **kw: quiz), \
                    mock.patch.object(main, "review", lambda tg, chat, draft, regen, **kw: (Decision.APPROVED, draft)):
                tracker = main._open_slot(config, now, "pm", PILLARS["poll"], False)
                main._execute(config, False, now, "pm", PILLARS["poll"], tracker)
            entry = H.load_history(history_path)[-1]
            self.assertEqual((entry["kind"], entry["covers"], entry["status"]), (QUIZ, ["zero-01"], "published"))


# ---- saturation, avoidance, the report and keyword fixes (approved P1.2b repetition control) -------------------------

SAT_HISTORY = [post("Build an MCP server for Postgres", 1, "repos"), post("MCP client patterns", 2, "workflows"),
               post("Study notes: MCP", 1, "studynotes"), post("Interview prep: MCP", 2, "interview")]


class Saturation(unittest.TestCase):
    def test_two_new_posts_in_seven_days_saturate_a_subtopic_and_recaps_do_not_count(self):
        found = {c.subtopic: c.new for c in C.saturated(CUR, SAT_HISTORY, NOW)}
        self.assertEqual(found.get("mcp"), 2)
        self.assertEqual(C.saturated(CUR, SAT_HISTORY[:1] + SAT_HISTORY[2:], NOW), [])

    def test_lessons_count_and_old_posts_do_not(self):
        history = [lesson("mcp-01", 1, subtopics=["mcp"]), post("MCP client patterns", 2)]
        self.assertIn("mcp", {c.subtopic for c in C.saturated(CUR, history, NOW)})
        old = [post("Build an MCP server", 8), post("MCP client patterns", 9)]
        self.assertEqual(C.saturated(CUR, old, NOW), [])

    def test_avoidance_is_only_for_news_and_tool_posts(self):
        self.assertEqual(main.AVOIDING_PILLARS, {"repos", "workflows", "research"})
        with mock.patch.object(main, "load_curriculum", lambda: CUR):
            avoid = main._avoidance(SAT_HISTORY, NOW)
        self.assertIn(f"{CUR.subtopics['mcp'].name} (2 posts)", avoid.prompt_lines)
        self.assertEqual(avoid.hits(["A new MCP server"]), [CUR.subtopics["mcp"].name])
        self.assertEqual(avoid.hits(["Tokens explained"]), [])

    def test_avoidance_is_off_without_the_curriculum(self):
        def broken():
            raise OSError("missing")
        with mock.patch.object(main, "load_curriculum", broken), self.assertLogs("autopost", "WARNING"):
            self.assertIsNone(main._avoidance(SAT_HISTORY, NOW))

    def test_the_drafter_redrafts_a_hit_and_never_blocks(self):
        other = replace(SOURCE, title="A different tool", url="https://example.com/other")
        def hits(texts):  # the first source and the draft touch MCP; the second source does not
            return [] if texts and texts[0] == other.title else ["MCP"]
        client = DrafterClient([post_reply()] * 3)
        draft = main.draft_post(client, model="m", handle="@AgenticAIGenAI", pillar=PILLARS["repos"],
                                sources=[SOURCE, other], history=[], now=NOW, avoid=("MCP (2 posts)",), avoid_hits=hits)
        self.assertIn("AVOID THESE SUBTOPICS THIS WEEK", client.calls[0][0]["content"])
        self.assertEqual(len(client.calls), 3)  # two redrafts asked for, then published with the warning
        self.assertIn("a subtopic to avoid this week", client.calls[1][-1]["content"])
        self.assertNotIn("major news", client.calls[0][0]["content"] + client.calls[1][-1]["content"])
        self.assertTrue(draft.headline)

    def test_a_hit_is_redrafted_even_when_every_source_is_about_it(self):
        client = DrafterClient([post_reply()] * 3)  # rev 1 §5 literally: a hit is always a soft issue
        draft = main.draft_post(client, model="m", handle="@AgenticAIGenAI", pillar=PILLARS["repos"], sources=[SOURCE],
                                history=[], now=NOW, avoid=("MCP (2 posts)",), avoid_hits=lambda texts: ["MCP"])
        self.assertEqual(len(client.calls), 3)  # redrafted within the 3 attempts, then published (never blocked)
        self.assertTrue(draft.headline)

    def test_without_avoidance_the_prompt_is_unchanged(self):
        client = DrafterClient([post_reply()])
        main.draft_post(client, model="m", handle="@AgenticAIGenAI", pillar=PILLARS["repos"], sources=[SOURCE],
                        history=[], now=NOW)
        self.assertNotIn("AVOID THESE SUBTOPICS", client.calls[0][0]["content"])
        self.assertEqual(len(client.calls), 1)

    def test_the_admin_note_warns_about_a_hit(self):
        avoid = main.Avoidance(CUR, tuple(C.saturated(CUR, SAT_HISTORY, NOW)))
        draft = main.Draft(text="t", headline="A new MCP server", urls=[])
        self.assertTrue(any("already covered 2+ times" in n for n in main._draft_notes(draft, avoid)))
        self.assertEqual(main._draft_notes(main.Draft(text="t", headline="Tokens", urls=[]), avoid), [])

    def test_the_30_day_repeat_threshold_is_4(self):
        history = [post(f"MCP server {n}", n * 5 + 1, "repos") for n in range(3)]
        report = C.report(CUR, history, NOW)
        thirty = report[report.index("Topics in the last 30 days"):]
        self.assertIn("Repeated: none", thirty.split("Weekly plan")[0])
        history.append(post("MCP server 4", 20, "repos"))
        self.assertIn("Repeated (4+ published posts", C.report(CUR, history, NOW))


class KeywordFixes(unittest.TestCase):
    """The 11 false positives from the P1.1 review (m1) no longer match, and real phrasing still does."""

    FALSE_POSITIVES = {
        "GitHub token leaked": "tokens-context", "Stack trace debugging": "observability",
        "Budget-friendly laptops": "cost-control", "Request timeout errors": "rate-limits",
        "Planning your week": "planning", "Self-reflection for developers": "reflection",
        "Sampling rate for audio": "sampling", "Keyboard interrupt": "human-in-loop",
        "Interview with the founder": "interview-questions", "New model railway beats its benchmark": "releases",
        "This week in AI": "roundup",
    }
    TRUE_POSITIVES = {
        "Count the tokens in your prompt": "tokens-context", "Trace your agent's tool calls": "observability",
        "Set a token budget per agent": "cost-control", "Handle LLM API timeouts with backoff": "rate-limits",
        "How agents use planning": "planning", "Agent reflection loops": "reflection",
        "LLM sampling with temperature": "sampling", "LangGraph interrupt for human review": "human-in-loop",
        "Interview prep: RAG questions": "interview-questions", "New model tops LLM benchmark": "releases",
        "Weekly roundup of agent news": "roundup",
    }

    def test_false_positives_are_gone(self):
        for text, subtopic in self.FALSE_POSITIVES.items():
            self.assertNotIn(subtopic, C.tag_texts(CUR, [text]), text)

    def test_real_phrasing_still_matches(self):
        for text, subtopic in self.TRUE_POSITIVES.items():
            self.assertIn(subtopic, C.tag_texts(CUR, [text]), text)


# ---- the send-path guards --------------------------------------------------------------------------------------------

class RecapSendGuards(unittest.TestCase):
    """P1.2b adds no send path: recap modules send only from their draft's send methods, with the chat they are given,
    and practice.py sends nothing at all."""

    def calls(self, name):
        with open(os.path.join(ROOT, "autopost", name), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        owner = {}
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
            for node in ast.walk(fn):
                owner.setdefault(id(node), fn.name)
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr.startswith("send"):
                found.append((owner.get(id(node), "<module>"), ast.unparse(node)))
        return found, tree

    def test_recap_sends_only_inside_send_methods_to_the_given_chat(self):
        for name in ("cheatsheet.py", "poll.py"):
            found, _ = self.calls(name)
            self.assertTrue(found, name)
            for where, text in found:
                self.assertIn(where, ("send", "_send_pdf"), (name, text))
                self.assertTrue(text.startswith("tg.send_") and text.split("(", 1)[1].startswith("chat_id,"), (name, text))

    def test_practice_has_no_send_and_no_network(self):
        found, tree = self.calls("practice.py")
        self.assertEqual(found, [])
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        imported |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        for banned in ("requests", "publisher", "approval", "telegraph", "notes_page", "gitops", "claim", "ledger",
                       "statefiles", "history", "os", "shutil", "subprocess"):
            self.assertFalse(any(m == banned or m.endswith("." + banned) for m in imported), banned)

    def test_practice_writes_no_state(self):
        _, tree = self.calls("practice.py")
        names = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        attrs = {n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        self.assertNotIn("open", names)
        for banned in ("mark", "save", "save_history", "write", "write_text", "dump", "claim", "release", "append_record"):
            self.assertNotIn(banned, attrs)

    def test_the_draft_notes_go_to_the_admin_only(self):
        source = inspect.getsource(main._send_draft_notes)
        self.assertIn("tg.send_message(config.admin_chat_id", source)
        self.assertNotIn("channel_id", source)


# ---- review fixes: theme rules, card count, fallbacks, grounding, dates, duplicates, trimming, best effort -------------

class ThemeAndCardRules(FastAlbums):
    def test_study_notes_that_cover_lessons_must_name_a_theme(self):
        client = FakeClient([album_reply(covers=["zero-01"], challenge=CHALLENGE),
                             album_reply(covers=["zero-01"], theme="zero-01", challenge=CHALLENGE)])
        draft = self.draft("studynotes", client)
        self.assertEqual(len(client.calls), 2)
        self.assertIn('set "theme"', client.calls[1][-1]["content"])
        self.assertEqual(draft.theme, "zero-01")

    def test_an_interview_set_cannot_reuse_a_lesson_by_leaving_the_theme_out(self):
        history = [recap("interview", ["zero-01"], offset=60, theme="zero-01")] + WEEK
        c = ctx(history)
        linked = practice.linked_lessons(c, WEEK)
        hard, _ = practice.check_links(c, "interview", linked, ["zero-01"], "")
        self.assertTrue(hard and "suggested: zero-02" in hard[0])
        everything = [recap("interview", ["zero-01"], 60, theme="zero-01"),
                      recap("interview", ["zero-02"], 70, theme="zero-02")] + WEEK
        c = ctx(everything)
        hard, _ = practice.check_links(c, "interview", linked, ["zero-02"], "")
        self.assertTrue(hard and '"covers": []' in hard[0])
        self.assertEqual(practice.check_links(c, "interview", linked, [], "")[0], [])
        self.assertIn('give "covers": [] and "theme": ""', practice.prompt_block(c, "interview", linked))

    def test_the_challenge_comes_from_the_theme_lesson(self):
        c = ctx(WEEK)
        linked = practice.linked_lessons(c, WEEK)
        other = practice.Challenge("zero-02", "Write one reusable prompt template", ("Write it",), "A template")
        hard, _ = practice.check_challenge(c, "studynotes", linked, ["zero-01", "zero-02"], other, "zero-01")
        self.assertTrue(any("theme lesson zero-01" in h for h in hard))

    def test_five_cards_and_a_challenge_make_five_cards_on_the_first_attempt(self):
        client = FakeClient([album_reply(cards=5, covers=["zero-01"], theme="zero-01", challenge=CHALLENGE)])
        draft = self.draft("studynotes", client)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(len(draft.cards), 5)
        self.assertEqual(draft.cards[-1].title, practice.CHALLENGE_TITLE)
        prompt = client.calls[0][0]["content"]
        self.assertIn("REPLACES the 'what to try today' card", prompt)
        self.assertIn("Common mistakes:", prompt)

    def test_study_notes_whose_challenge_keeps_failing_fail_the_slot(self):
        bad = dict(CHALLENGE, steps=["a", "b", "c"])
        client = FakeClient([album_reply(covers=["zero-01"], theme="zero-01", challenge=bad)] * 3)
        with self.assertRaises(main.DraftError):
            self.draft("studynotes", client)
        self.assertEqual(len(client.calls), 3)

    def test_a_malformed_covers_with_lessons_is_redrafted(self):
        client = FakeClient([album_reply(covers="zero-01"), album_reply(covers=["zero-01"])])
        draft = self.draft("cheatsheet", client, WEEK + [post("Fourth post", 2)])
        self.assertEqual(len(client.calls), 2)
        self.assertIn("'covers' must be a list", client.calls[1][-1]["content"])
        self.assertEqual(draft.covers, ("zero-01",))


class ReviewFixes(unittest.TestCase):
    def test_a_quiz_whose_covers_keep_failing_fails_the_slot(self):
        client = FakeClient([quiz_reply(["zero-09"])] * 3)
        with self.assertRaises(main.DraftError):
            draft_poll(client, model="m", history=WEEK, now=NOW, kind=QUIZ, rng=random.Random(1), practice_ctx=ctx(WEEK))
        self.assertEqual(len(client.calls), 3)

    def test_a_quiz_without_linked_lessons_ignores_covers(self):
        history = [post("Agent loop guards"), post("RAG eval", 2)]
        client = FakeClient([quiz_reply("not-a-list")])
        quiz = draft_poll(client, model="m", history=history, now=NOW, kind=QUIZ, rng=random.Random(1),
                          practice_ctx=ctx(history))
        self.assertEqual((len(client.calls), quiz.covers), (1, ()))

    def test_grounding_accepts_the_lessons_own_words(self):
        c = ctx(WEEK)
        linked = practice.linked_lessons(c, WEEK)
        zero01 = next(item for item in linked if item.id == "zero-01")
        words = sorted(practice._words(" ".join([zero01.objective, zero01.outcome])))[:2]
        grounded = practice.Challenge("zero-01", f"Write down {words[0]} and {words[1]} for one prompt", ("Do it",), "Done")
        self.assertEqual(practice.check_challenge(c, "studynotes", linked, ["zero-01"], grounded, "zero-01"), ([], []))

    def test_based_on_puts_the_lesson_first_and_shortens_the_series(self):
        line = practice.based_on("Hybrid retrieval and reranking", "build", 3, 5, "Project: " + "a docs Q&A assistant " * 5)
        self.assertTrue(line.startswith("Hybrid retrieval and reranking (BUILD part 3/5, Project: a docs"))
        self.assertTrue(line.endswith("…)"))
        self.assertLessEqual(len(line), practice.BASED_ON_MAX)
        for lid, lesson_ in CUR.lessons.items():
            series = CUR.get_series(lesson_.series)
            text = practice.based_on(lesson_.title, series.track, lesson_.part, series.parts, series.title)
            self.assertLessEqual(len(text), practice.BASED_ON_MAX, lid)

    def test_dates_must_be_exact_iso_dates(self):
        c = ctx(WEEK)
        for bad in (20261211, day(1) + "junk", "11/12/2026", None, ["2026-12-11"]):
            self.assertFalse(practice.is_linkable({**lesson("zero-01"), "date": bad}, c), bad)
        self.assertFalse(practice.is_linkable(lesson("zero-01", -1), c))  # dated in the future

    def test_rejected_dry_run_and_uncertain_statuses_never_count(self):
        for status in ("rejected", "dry-run", "uncertain", "publishing", "Published", "published "):
            history = [lesson("zero-01", status=status)]
            self.assertEqual(ctx(history).published, frozenset(), status)

    def test_a_publishing_record_without_a_published_entry_blocks_and_a_confirmed_entry_wins(self):
        records = [{"slot_id": "2026-12-12-1000-IST", "status": L.PUBLISHING, "lesson_id": "zero-02"}]
        self.assertEqual(ctx([lesson("zero-01")], records).published, {"zero-01"})  # zero-02 may be out: not used
        # history says exactly "published" (the send was confirmed), so the lesson counts (rev 2 §G)
        self.assertEqual(ctx([lesson("zero-01"), lesson("zero-02")], records).published, {"zero-01", "zero-02"})

    def test_practised_window_boundaries(self):
        history = WEEK + [recap("cheatsheet", ["zero-01"], 14), recap("cheatsheet", ["zero-01"], 15),
                          recap("cheatsheet", ["zero-02"], -1)]
        self.assertEqual(ctx(history).practised, {"zero-01": 1})

    def test_a_lesson_published_twice_counts_once(self):
        history = [lesson("zero-01", 3, mid=1), lesson("zero-01", 2, mid=2), lesson("zero-01", 1, mid=3),
                   post("Agent loop guards", 1)]
        kept = practice.recap_history(history, ctx(history))
        self.assertEqual([e.get("message_id") for e in kept if e.get("lesson_id")], [3])
        with mock.patch.object(main, "load_curriculum", lambda: CUR):
            pillar = main._resolve_pillar(PILLARS["interview"], history, NOW, ctx(history))
        self.assertEqual(pillar.key, "workflows")  # 2 distinct posts, interview needs 3

    def test_skipped_themed_recaps_are_trimmed_and_published_ones_are_kept(self):
        skipped = recap("studynotes", ["zero-01"], 400, status="skipped", theme="zero-01")
        published = recap("studynotes", ["zero-02"], 400, theme="zero-02")
        filler = [post(f"Filler {n}", 1) for n in range(H.HISTORY_LIMIT + 5)]
        for trim in (H.trimmed, statefiles.trim_history):
            kept = trim([skipped, published] + filler)
            self.assertNotIn(skipped, kept)
            self.assertIn(published, kept)
        self.assertFalse(H.kept_forever({"theme": 3, "status": "published"}))

    def test_bad_history_never_stops_a_post(self):
        bad = WEEK + [{"pillar": ["studynotes"], "status": "published", "headline": "x", "subtopics": [["mcp"]],
                       "date": day(1)}]
        with mock.patch.object(main, "load_curriculum", lambda: CUR), \
                mock.patch.object(main.practice, "build", side_effect=TypeError("unhashable")), \
                self.assertLogs("autopost", "WARNING"):
            self.assertIsNone(main._practice_context(bad, None, NOW))
        with mock.patch.object(main, "load_curriculum", lambda: CUR), \
                mock.patch.object(main.curriculum, "saturated", side_effect=TypeError("unhashable")), \
                self.assertLogs("autopost", "WARNING"):
            self.assertIsNone(main._avoidance(bad, NOW))
        with mock.patch.object(main, "load_curriculum", lambda: CUR):
            main._practice_context(bad, None, NOW)  # and the real code copes with it too
            main._avoidance(bad, NOW)


# ---- lesson-post links (rev 1 §4 mock-up, rev 2 §G): verified message IDs only ----------------------------------------

HANDLE = "@AgenticAIGenAI"


class LessonPostLinks(FastAlbums):
    def links(self, history, covers, records=(), handle=HANDLE):
        c = ctx(history, records)
        return practice.built_from(c, practice.linked_lessons(c, history), covers, handle)

    def test_a_published_lesson_links_to_its_recorded_post(self):
        history = [lesson("zero-01", 3, mid=41), lesson("zero-02", 2, mid=42)]
        line = self.links(history, ["zero-01", "zero-02"])
        self.assertEqual(line, '📚 Built from: LEARN · Agentic AI from Zero: '
                               '<a href="https://t.me/AgenticAIGenAI/41">part 1</a>, '
                               '<a href="https://t.me/AgenticAIGenAI/42">part 2</a>')

    def test_the_link_has_the_same_form_as_the_p12a_previous_link(self):
        from autopost.lessondraft import channel_name
        self.assertEqual(practice.post_url(HANDLE, 47), f"https://t.me/{channel_name(HANDLE)}/47")

    def test_a_missing_message_id_names_the_lesson_without_a_link(self):
        entry = lesson("zero-01", 3)
        del entry["message_id"]
        self.assertEqual(self.links([entry], ["zero-01"]), "📚 Built from: LEARN · Agentic AI from Zero: part 1")

    def test_malformed_references_are_never_linked(self):
        for bad in (0, -5, "47", 4.0, True, [47], {"id": 47}):
            history = [lesson("zero-01", 3, message_id=bad)]
            line = self.links(history, ["zero-01"])
            self.assertNotIn("<a ", line, bad)
            self.assertIn("part 1", line, bad)

    def test_disagreeing_references_are_not_verified(self):
        history = [lesson("zero-01", 3, mid=41)]
        records = [{"slot_id": "2026-12-10-1000-IST", "status": L.PUBLISHED, "lesson_id": "zero-01", "message_id": 99}]
        self.assertNotIn("<a ", self.links(history, ["zero-01"], records))
        same = [dict(records[0], message_id=41)]
        self.assertIn("/41", self.links(history, ["zero-01"], same))
        malformed = [dict(records[0], message_id="41")]
        self.assertNotIn("<a ", self.links(history, ["zero-01"], malformed))

    def test_a_ledger_message_fills_a_history_entry_without_one(self):
        entry = lesson("zero-01", 3)
        del entry["message_id"]
        records = [{"slot_id": "2026-12-10-1000-IST", "status": L.PUBLISHED, "lesson_id": "zero-01", "message_id": 77}]
        self.assertIn('<a href="https://t.me/AgenticAIGenAI/77">part 1</a>', self.links([entry], ["zero-01"], records))

    def test_unpublished_or_unconfirmed_lessons_are_never_named_or_linked(self):
        for status in ("skipped", "failed", "expired", "publishing", "draft", "rejected", "dry-run"):
            history = [lesson("zero-01", 3, status=status, message_id=41)]
            self.assertEqual(self.links(history, ["zero-01"]), "", status)
        records = [{"slot_id": "2026-12-12-1000-IST", "status": L.PUBLISHING, "lesson_id": "zero-02"}]
        c = ctx([lesson("zero-02", 2, status="skipped", message_id=42)], records)
        self.assertNotIn("zero-02", c.messages)
        self.assertEqual(practice.verified_messages([lesson("zero-03", 2, message_id=5)], [], frozenset()), {})

    def test_mixed_valid_and_invalid_lessons_link_only_the_verified_ones(self):
        bare = lesson("zero-02", 2)
        del bare["message_id"]
        history = [lesson("zero-01", 3, mid=41), bare, lesson("zero-03", 1, message_id="x"),
                   lesson("zero-04", 1, status="skipped", message_id=44), lesson("p-research-01", 1, mid=51)]
        line = self.links(history, ["zero-01", "zero-02", "zero-03", "zero-04", "p-research-01", "not-a-lesson"])
        self.assertIn('<a href="https://t.me/AgenticAIGenAI/41">part 1</a>, part 2, part 3', line)
        self.assertNotIn("part 4", line)  # skipped: not linkable, so never named
        self.assertNotIn("not-a-lesson", line)
        self.assertIn('BUILD · ', line)
        self.assertIn('<a href="https://t.me/AgenticAIGenAI/51">step 1</a>', line)  # BUILD steps stay steps
        self.assertEqual(line.count("<a "), 2)

    def test_an_invalid_channel_handle_gives_no_links(self):
        history = [lesson("zero-01", 3, mid=41)]
        for handle in ("", "@", "@bad handle", "@ab", "https://t.me/x", "@1abcdef"):
            self.assertNotIn("<a ", self.links(history, ["zero-01"], handle=handle), handle)

    def test_the_album_caption_carries_the_links_and_passes_its_checks(self):
        history = [lesson("zero-01", 3, mid=41), lesson("zero-02", 2, mid=42), post("Agent loop guards", 1),
                   post("RAG evaluation layers", 4)]
        client = FakeClient([album_reply(headline="Cheat sheet: tokens and prompts", covers=["zero-02", "zero-01"])])
        draft = self.draft("cheatsheet", client, history)
        self.assertEqual(len(client.calls), 1)
        self.assertIn('<a href="https://t.me/AgenticAIGenAI/41">part 1</a>, '
                      '<a href="https://t.me/AgenticAIGenAI/42">part 2</a>', draft.text)
        self.assertEqual(cheatsheet.check_markup(draft.text), [])

    def test_no_line_when_nothing_is_covered_and_captions_are_as_before_without_lessons(self):
        history = [post(f"Post {n}", n) for n in range(1, 5)]
        client = FakeClient([album_reply()])
        draft = self.draft("cheatsheet", client, history)
        self.assertNotIn("Built from", draft.text)
        spec = cheatsheet.parse_cheatsheet(album_reply())
        self.assertEqual(cheatsheet.build_caption(spec, PILLARS["cheatsheet"], HANDLE),
                         cheatsheet.build_caption(spec, PILLARS["cheatsheet"], HANDLE, ""))

    def test_a_draft_with_bad_covers_gets_no_links(self):
        history = [lesson("zero-01", 3, mid=41)] + WEEK[2:] + [post("Fourth post", 2)]
        client = FakeClient([album_reply(covers=["zero-01", "zero-09"]), album_reply(covers=["zero-01"])])
        draft = self.draft("cheatsheet", client, history)
        self.assertEqual(len(client.calls), 2)
        self.assertIn("/41", draft.text)


class LedgerOnlyLessons(unittest.TestCase):
    """A lesson published only according to the ledger (no history entry) counts as published, but has no recap
    material (ledger records hold no notes), so it is never offered, covered or linked: fail closed."""

    def test_counted_as_published_but_never_offered_or_linked(self):
        records = [{"slot_id": "2026-12-11-1000-IST", "status": L.PUBLISHED, "lesson_id": "zero-03", "message_id": 70,
                    "headline": "Lesson zero-03", "date": day(2), "pillar": "lesson"}]
        history = WEEK[2:]
        c = ctx(history, records)
        self.assertIn("zero-03", c.published)
        self.assertEqual(c.messages, {"zero-03": 70})  # the post is known ...
        self.assertEqual(practice.linked_lessons(c, practice.recap_history(history, c)), [])  # ... but not usable
        self.assertEqual(practice.built_from(c, [], ["zero-03"], HANDLE), "")
        self.assertTrue(practice.check_links(c, "cheatsheet", [], ["zero-03"])[0])  # covering it is a hard issue

    def test_a_manually_resolved_entry_without_notes_is_not_recap_material(self):
        resolved = {"date": day(2), "slot": "am", "pillar": "lesson", "headline": "Lesson zero-03", "urls": [],
                    "status": "published", "message_id": 70, "lesson_id": "zero-03", "resolved": "manual"}
        history = [resolved] + WEEK[2:]
        c = ctx(history)
        kept = practice.recap_history(history, c)
        self.assertIn(resolved, kept)  # linkable entry ...
        self.assertNotIn(resolved, cheatsheet.week_lessons(kept, NOW, 7))  # ... but no notes, so no material


if __name__ == "__main__":
    unittest.main()
