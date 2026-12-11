"""Make the state durable on GitHub before anything is sent (D1, D2, D8).

After the admin approves, and before the Telegram call:
- every approved post (non-lesson) gets a **checkpoint**: the state files, with this attempt marked `publishing`,
  are committed on the fetched tip and pushed (never forced). It counts only when a fresh fetch shows the
  record on GitHub: the push's exit code is never trusted. Up to 3 attempts within 30 seconds;
- a lesson or build post gets a **claim** instead: the same commit also carries a new owner entry in the lesson's
  claim record, built on the fetched tip T with T as the only parent, so two runs can never both claim one lesson.
  The send happens only after checks V1-V4 on a fresh fetch.

If the state cannot be confirmed, nothing is sent (fail closed) and there is no automatic retry. Only GitHub
Actions runs that publish for real do this; dry runs never run git, and laptop runs never push.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Callable

from . import gitops, ledgerdoc, lessonrec, statefiles
from .ledgerio import LESSON_KIND, canon

log = logging.getLogger(__name__)

CHECKPOINT_MESSAGE = "chore: checkpoint ledger before publishing [skip ci]"
POSTED_MESSAGE = "chore: record published post [skip ci]"
STATE_FILES = (statefiles.HISTORY_FILE, statefiles.LEDGER_FILE, statefiles.SUBSCRIBERS_FILE)
ATTEMPTS = 3
BUDGET_SECONDS = 30.0
NOT_CONFIRMED = "Checkpoint not confirmed; nothing was sent"


@dataclass
class Repo:
    cwd: str
    remote: str = "origin"
    branch: str = "main"
    clock: Callable[[], float] = time.monotonic
    budget: float = BUDGET_SECONDS
    attempts: int = ATTEMPTS
    sleep: Callable[[float], None] = time.sleep


def repo_from_env(ledger_path: str, env=os.environ) -> Repo | None:
    """Only a GitHub Actions run pushes; anywhere else this is None (local runs never push)."""
    if env.get("GITHUB_ACTIONS") != "true":
        return None
    return Repo(os.path.dirname(os.path.abspath(ledger_path)), branch=(env.get("GITHUB_REF_NAME") or "main").strip())


def _local(repo: Repo, name: str) -> bytes:
    path = os.path.join(repo.cwd, name)
    if not os.path.exists(path):
        return b""
    with open(path, "rb") as fh:
        return fh.read()


def _merged_files(repo: Repo, tip: str, ledger_bytes: bytes | None = None) -> dict[str, bytes]:
    """The state files merged onto the tip, entry by entry (the same merge as the save step).

    Raises GitError when a file on the tip cannot be read (never merged as if it were empty) and ValueError when one
    cannot be parsed: either way nothing is committed."""
    files = {}
    for name in STATE_FILES:
        theirs = gitops.show(repo.cwd, tip, name) or b""
        ours = ledger_bytes if (name == statefiles.LEDGER_FILE and ledger_bytes is not None) else _local(repo, name)
        if not theirs.strip() and not ours.strip():
            continue
        files[name] = statefiles.merged_text(name, theirs, ours).encode("utf-8")
    return files


def _slot(doc: ledgerdoc.Doc, sid: str) -> dict | None:
    for record in reversed(doc.slots):
        if record.get("slot_id") == sid:
            return record
    return None


def _remote_doc(repo: Repo, tip: str) -> ledgerdoc.Doc:
    return ledgerdoc.parse_doc(gitops.show(repo.cwd, tip, statefiles.LEDGER_FILE) or b"[]")


def _remote_history(repo: Repo, tip: str) -> list:
    data = gitops.show(repo.cwd, tip, statefiles.HISTORY_FILE) or b"[]"
    text = data.decode("utf-8")
    return json.loads(text) if text.strip() else []


def _attempt_on_github(doc: ledgerdoc.Doc, sid: str, run_id: str, attempts: int, token: str | None = None) -> bool:
    record = _slot(doc, sid)
    return (
        record is not None and record.get("status") == "publishing" and str(record.get("run_id", "")) == str(run_id)
        and int(record.get("attempts") or 0) == int(attempts) and (token is None or record.get("claim_token") == token)
    )


def _out_of_time(repo: Repo, start: float) -> bool:
    return repo.clock() - start >= repo.budget


def checkpoint(repo: Repo, sid: str, run_id: str, attempts: int) -> bool:
    """D1 for a non-lesson post. True only when a fetch shows this attempt `publishing` on GitHub."""
    start = repo.clock()
    for attempt in range(1, repo.attempts + 1):
        if attempt > 1 and _out_of_time(repo, start):
            break
        tip = gitops.fetch(repo.cwd, repo.remote, repo.branch)
        if tip is None:
            continue
        try:
            if _attempt_on_github(_remote_doc(repo, tip), sid, run_id, attempts):
                return True  # case A: an earlier push landed although it reported failure
            commit = gitops.commit_on(repo.cwd, tip, _merged_files(repo, tip), CHECKPOINT_MESSAGE)
        except (gitops.GitError, ValueError) as exc:
            log.warning("Checkpoint attempt %d failed: %s", attempt, gitops.safe(str(exc)))
            continue
        result = gitops.push(repo.cwd, repo.remote, commit, repo.branch)
        log.info("Checkpoint push %d: %s", attempt, result.kind)
        after = gitops.fetch(repo.cwd, repo.remote, repo.branch)  # confirmed by a fresh fetch, never by the exit code
        if after is not None:
            try:
                if _attempt_on_github(_remote_doc(repo, after), sid, run_id, attempts):
                    return True
            except (gitops.GitError, ValueError) as exc:
                log.warning("Could not read the remote ledger: %s", gitops.safe(str(exc)))
    return False


def push_posted(repo: Repo) -> bool:
    """D2: best effort, right after the post is recorded. A failure only logs a warning; the final save still runs."""
    for _ in range(2):
        tip = gitops.fetch(repo.cwd, repo.remote, repo.branch)
        if tip is None:
            continue
        try:
            commit = gitops.commit_on(repo.cwd, tip, _merged_files(repo, tip), POSTED_MESSAGE)
        except (gitops.GitError, ValueError) as exc:
            log.warning("Post-send push failed: %s", gitops.safe(str(exc)))
            return False
        if gitops.push(repo.cwd, repo.remote, commit, repo.branch).kind == gitops.OK:
            return True
    log.warning("Post-send push did not land; the final save will record the post.")
    return False


# --- lessons -----------------------------------------------------------------------------------------------------

def published_reason(lesson_id: str, history: list, slot_records: list, exclude_sid: str | None = None,
                     include_publishing: bool = True) -> str:
    """Why the lesson must not be sent again ('' if nothing in history or slot records says so).

    With include_publishing=False only a recorded publication counts; a slot left `publishing` is then left to the
    claim record, which names the owner more precisely (G7), and is checked after it.
    """
    for entry in history:
        if isinstance(entry, dict) and entry.get("lesson_id") == lesson_id and entry.get("status") == "published":
            return f"Lesson {lesson_id} is already published (message {entry.get('message_id', '?')}); not sent again"
    for record in slot_records:
        if not isinstance(record, dict) or record.get("lesson_id") != lesson_id or record.get("slot_id") == exclude_sid:
            continue
        if record.get("status") == "published":
            return f"Lesson {lesson_id} is already published (message {record.get('message_id', '?')}); not sent again"
        if include_publishing and record.get("status") == "publishing" and not record.get("resolved_as"):
            return f"Lesson {lesson_id} may already be in the channel (slot {record.get('slot_id')} stopped while publishing); not sent"
    return ""


def blocked_reason(doc: ledgerdoc.Doc, lesson_id: str, v: ledgerdoc.View | None = None) -> str:
    """'' when the claim record and the quarantine allow a claim; otherwise the refusal text."""
    v = v or ledgerdoc.view(doc)
    if v.claimable(lesson_id):
        return ""
    a = v.analyses.get(lesson_id)
    if a is not None and a.published and not a.open and not a.k5:
        return f"Lesson {lesson_id} is already published (message {a.message_id}); not sent again"
    if a is not None and a.owner and not a.open and not a.k5:
        o = json.loads(a.owner)
        return f"lesson {lesson_id} is claimed by {o[0]} (run {o[1]}, attempt {o[2]})"
    state = a.state if a else "no record"
    why = "conflict" if (a and (a.open or a.k5)) else ("quarantine" if v.quarantine_open else state)
    return f"lesson {lesson_id} is blocked on GitHub ({state}, {why}); not sent"


@dataclass
class ClaimOutcome:
    status: str  # "confirmed", "refused", "selfcheck", "unconfirmed"
    reason: str = ""
    identity: list | None = None
    pushed: bool = False  # a claim commit may be on GitHub (so our owner entry is kept as evidence)
    copies: list = field(default_factory=list)


def lesson_copy(lesson_id: str, entry: dict, previous: list | None = None, resolutions: dict | None = None) -> dict:
    """One copy of a lesson record: our owner entry plus the predecessors it supersedes, released (B.8). Rule I-S is
    checked per copy (B.3.2), so a copy naming a predecessor must also carry it and its release-type evidence. For a
    predecessor released by hand that evidence is a state resolution: it is copied verbatim from GitHub's tip
    (`resolutions` of those identities only), never written by the bot (I-B). The save merges copies (B.2)."""
    return {"slot_id": lessonrec.LESSON_PREFIX + lesson_id, "kind": LESSON_KIND, "lesson_id": lesson_id,
            "owner": entry, "previous": list(previous or []), "resolutions": dict(resolutions or {}), "acks": [],
            "malformed": [], "alerted": []}


def with_fact(copy: dict, fact: dict) -> dict:
    """The same copy with one more bot fact on our own owner entry (never on another owner's)."""
    return dict(copy, owner=dict(copy["owner"], facts=[fact]))


def predecessor_resolutions(doc: ledgerdoc.Doc, lesson_id: str, entry: dict) -> dict:
    """The state resolutions GitHub's tip holds for the identities the new entry supersedes, unchanged."""
    rec = doc.lessons.get(lesson_id)
    if rec is None:
        return {}
    named = {canon(lessonrec.identity_of(e)) for e in entry["supersedes"]}
    return {key: rec.resolutions_of(key) for key in sorted(named) if rec.resolutions.get(key)}


def predecessors(doc: ledgerdoc.Doc, lesson_id: str, entry: dict) -> list:
    """The owner entries named in the new entry's supersedes, as merged on the fetched tip (with their releases)."""
    rec = doc.lessons.get(lesson_id)
    if rec is None:
        return []
    named = {canon(lessonrec.identity_of(e)) for e in entry["supersedes"]}
    return [o.to_json() for key, o in sorted(rec.owners.items()) if key in named]


def new_owner(doc: ledgerdoc.Doc, lesson_id: str, identity: list, claimed_at: str, base_tip: str) -> dict:
    """B.8: seq = highest recorded seq + 1; supersedes = every owner at the highest seq, as released."""
    rec = doc.lessons.get(lesson_id)
    seqs = [s for o in rec.owners.values() for s in o.values("seq")] if rec else []
    top = max(seqs) if seqs else 0
    supersedes = []
    if rec and top:
        for key, owner in sorted(rec.owners.items()):
            if top in owner.values("seq"):
                i = owner.ident
                supersedes.append({"slot_id": i[0], "run_id": i[1], "attempt": i[2], "token": i[3], "seq": top, "state": "released"})
    return {
        "slot_id": identity[0], "run_id": identity[1], "attempt": identity[2], "token": identity[3],
        "seq": top + 1, "claimed_at": claimed_at, "base_tip": base_tip, "supersedes": lessonrec.cset(supersedes), "facts": [],
    }


def self_check(candidate: ledgerdoc.Doc, lesson_id: str, identity: list, token: str, texts: list[str]) -> str:
    """B.8 step 5: '' when the claim is sound, otherwise the finding (no commit, no push, no send)."""
    if any(token in t for t in texts):
        return "token already used"
    rec = candidate.lessons.get(lesson_id)
    key = canon(identity)
    if rec is None or key not in rec.owners:
        return "the new owner entry is not well-formed"
    if any(f["kind"] == "integrity_error" for f in rec.owners[key].facts.values()):
        return "a named predecessor is missing or not released (I-S)"
    v = ledgerdoc.view(candidate)
    a = v.analyses[lesson_id]
    if a.open:
        return "open key " + a.open[0]
    if v.quarantine_open:
        return "open quarantine key " + v.quarantine_open[0]
    if a.k5 or a.owner != key:
        return "the new owner is not the single current owner"
    return ""


def verify(repo: Repo, tip: str, commit: str, lesson_id: str, identity: list, sid: str, run_id: str, attempts: int) -> str:
    """V1-V4 on a fetched tip: '' when all hold, else what failed."""
    if not gitops.is_ancestor(repo.cwd, commit, tip):
        return "V1: the claim commit is not on GitHub"
    doc = _remote_doc(repo, tip)
    v = ledgerdoc.view(doc)
    a = v.analyses.get(lesson_id)
    if a is None or a.owner != canon(identity) or a.open or a.k5 or v.quarantine_open:
        return "V2: " + (blocked_reason(doc, lesson_id, v) or "the current owner is not this run")
    if not _attempt_on_github(doc, sid, run_id, attempts, identity[3]):
        return "V3: this attempt is not publishing on GitHub"
    reason = published_reason(lesson_id, _remote_history(repo, tip), doc.slots, exclude_sid=sid)
    if reason:
        return "V4: " + reason
    return ""


def claim(repo: Repo, *, lesson_id: str, tracker, now_stamp: str, token_source: Callable[[], str] = lambda: secrets.token_hex(16),
          on_refused_push: Callable[[str], None] | None = None,
          on_pushed: Callable[[dict], None] | None = None) -> ClaimOutcome:
    """The claim transaction (S5). `tracker` is the slot's ledger tracker (status `publishing`, `checkpoint`).

    `on_pushed(copy)` is called as soon as a claim commit may be on GitHub, before it is verified, so the caller holds
    our owner entry even if the run stops (an error or a cancel) during verification and can end its liveness."""
    sid, run_id, attempts = tracker.record["slot_id"], str(tracker.record.get("run_id") or ""), int(tracker.record.get("attempts") or 0)
    start = repo.clock()
    for attempt in range(1, repo.attempts + 1):
        if attempt > 1 and _out_of_time(repo, start):
            break
        tip = gitops.fetch(repo.cwd, repo.remote, repo.branch)
        if tip is None:
            continue
        try:
            remote_bytes = gitops.show(repo.cwd, tip, statefiles.LEDGER_FILE) or b"[]"
            doc_t = ledgerdoc.parse_doc(remote_bytes)
            history_t = _remote_history(repo, tip)
        except (gitops.GitError, ValueError) as exc:  # unreadable is never "empty" (audit C1): nothing is pushed
            return ClaimOutcome("unconfirmed", f"could not read the state on GitHub: {gitops.safe(str(exc))}")
        reason = (published_reason(lesson_id, history_t, doc_t.slots, include_publishing=False)
                  or blocked_reason(doc_t, lesson_id) or published_reason(lesson_id, history_t, doc_t.slots))
        if reason:
            return ClaimOutcome("refused", reason)
        token = token_source()
        identity = [sid, run_id, attempts, token]
        if not lessonrec.valid_identity(identity):
            return ClaimOutcome("selfcheck", "claim self-check failed: identity outside the allowed characters")
        entry = new_owner(doc_t, lesson_id, identity, now_stamp, tip)
        local_text = json.dumps(tracker.records, ensure_ascii=False)
        tracker.record["claim_token"] = token
        copy = lesson_copy(lesson_id, entry, predecessors(doc_t, lesson_id, entry),
                           predecessor_resolutions(doc_t, lesson_id, entry))
        local_doc = ledgerdoc.doc_from_records(tracker.records + [copy])
        candidate = ledgerdoc.merge_docs(doc_t, local_doc)
        finding = self_check(candidate, lesson_id, identity, token, [remote_bytes.decode("utf-8"), local_text])
        if finding:
            tracker.record.pop("claim_token", None)
            return ClaimOutcome("selfcheck", f"claim self-check failed: {finding}")
        ledger_bytes = ledgerdoc.dumps(ledgerdoc.doc_records(candidate)).encode("utf-8")
        try:
            commit = gitops.commit_on(repo.cwd, tip, _merged_files(repo, tip, ledger_bytes), CHECKPOINT_MESSAGE)
        except (gitops.GitError, ValueError) as exc:
            tracker.record.pop("claim_token", None)
            log.warning("Claim commit failed: %s", gitops.safe(str(exc)))
            continue
        result = gitops.push(repo.cwd, repo.remote, commit, repo.branch)
        log.info("Claim push %d for %s: %s", attempt, lesson_id, result.kind)
        if result.kind == gitops.REJECTED:
            tracker.record.pop("claim_token", None)
            note = f"claim refused: lost to {tip[:12]}"
            if on_refused_push:
                on_refused_push(note)
            continue  # nothing was added to the claim record: rebuild on the new tip
        # OK or ambiguous: from here on never a second claim; only verify until the time is up.
        if on_pushed:
            on_pushed(copy)
        outcome = ClaimOutcome("unconfirmed", "not verified in time", identity, True, [copy])
        try:
            return _verify_until(repo, start, tip, commit, lesson_id, identity, sid, run_id, attempts, copy, outcome)
        except Exception as exc:  # noqa: BLE001 - any failure here: unconfirmed, never sent (audit M1)
            log.warning("Claim verification failed: %s", type(exc).__name__)
            outcome.reason = f"the claim could not be verified ({type(exc).__name__})"
            return outcome
    return ClaimOutcome("unconfirmed", "the claim could not be pushed in time")


def _verify_until(repo: Repo, start: float, tip: str, commit: str, lesson_id: str, identity: list, sid: str,
                  run_id: str, attempts: int, copy: dict, outcome: ClaimOutcome) -> ClaimOutcome:
    """V1-V4 on fresh fetches until they hold, one fails for good, or the time is up."""
    first = True
    while first or not _out_of_time(repo, start):
        first = False
        after = gitops.fetch(repo.cwd, repo.remote, repo.branch)
        if after is not None:
            try:
                problem = verify(repo, after, commit, lesson_id, identity, sid, run_id, attempts)
            except (gitops.GitError, ValueError) as exc:  # unreadable: keep waiting; never taken as confirmed
                outcome.reason = f"could not read the state on GitHub: {gitops.safe(str(exc))}"
                repo.sleep(0.5)
                continue
            if not problem:
                return ClaimOutcome("confirmed", "", identity, True, [copy])
            outcome.reason = problem
            if not problem.startswith("V1"):
                return outcome  # a conflict or a rival owner: fail closed at once
            if after != tip:
                # G45: the branch moved on from T without our commit. Nothing is ever forced, so a commit whose
                # only parent is T can no longer land: waiting out the budget would end the same way.
                outcome.reason = "V1: the claim commit can no longer land (GitHub moved on without it)"
                return outcome
        repo.sleep(0.5)
    return outcome
