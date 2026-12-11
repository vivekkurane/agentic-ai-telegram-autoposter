"""The few git operations the checkpoint, the lesson claim and `--resolve-lesson` need.

Rules (rev 3 to rev 8, C-33, C-42b):
- fixed argument lists, never a shell; output is redacted before it is logged;
- nothing is ever force-pushed: every push is `git push --porcelain <remote> <commit>:refs/heads/<branch>`, which
  the server applies only if the branch still points at the commit's parent (a fast-forward);
- a push result is classified from the porcelain ref line: a definite rejection (`!` with "non-fast-forward" or
  "fetch first", or, decision G44, `!` "[remote rejected]" with "incorrect old value provided" or "cannot lock ref":
  the server's own compare-and-swap refused the update because another push landed first), success, or ambiguous
  (anything else: lost connection, no ref line);
- success is never taken from the exit code alone: callers fetch again and read the remote state;
- commits are built on a fetched tip with that tip as the only parent, through a private index, so the working
  tree and the user's index are never touched.
"""
from __future__ import annotations

import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass

from .redact import env_secrets, redact

log = logging.getLogger(__name__)

TIMEOUT = 20  # seconds per git command
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
OK, REJECTED, AMBIGUOUS = "ok", "rejected", "ambiguous"


class GitError(Exception):
    pass


def _env(extra: dict | None = None, bot: bool = True) -> dict:
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    for key, value in (("GIT_AUTHOR_NAME", BOT_NAME), ("GIT_AUTHOR_EMAIL", BOT_EMAIL),
                       ("GIT_COMMITTER_NAME", BOT_NAME), ("GIT_COMMITTER_EMAIL", BOT_EMAIL)):
        if bot and not _configured(key):  # laptop commands (--resolve-lesson) commit as you, from your git config
            env.setdefault(key, value)
    env.update(extra or {})
    return env


def _configured(key: str) -> bool:
    return bool(os.environ.get(key))


# Tests replace this to inject faults around real git (GitFaults): it receives the argv and returns a result.
def _default_runner(args: list[str], cwd: str, env: dict, stdin: bytes | None, timeout: int):
    return subprocess.run(args, cwd=cwd, env=env, input=stdin, capture_output=True, timeout=timeout)


runner = _default_runner


def run(args: list[str], cwd: str, *, stdin: bytes | None = None, env: dict | None = None, check: bool = True,
        timeout: int = TIMEOUT, bot: bool = True) -> subprocess.CompletedProcess:
    if not args or args[0] != "git":
        raise GitError("only git commands are run here")
    if any(a in ("--force", "-f", "--force-with-lease") or (a.startswith("+") and ":" in a) for a in args[1:]):
        raise GitError("force is never used")
    try:
        result = runner(list(args), cwd, _env(env, bot), stdin, timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git {args[1] if len(args) > 1 else ''} failed: {type(exc).__name__}") from None
    if check and result.returncode != 0:
        raise GitError(f"git {args[1]} failed: {safe(result.stderr)}")
    return result


def safe(output) -> str:
    """Redacted, one line, short: safe to log."""
    text = output.decode("utf-8", "replace") if isinstance(output, (bytes, bytearray)) else str(output or "")
    return redact(" ".join(text.split()), env_secrets(os.environ))[:300]


def fetch(cwd: str, remote: str, branch: str) -> str | None:
    """Fetch the branch; its tip SHA, or None when the fetch failed."""
    try:
        run(["git", "fetch", "-q", remote, f"refs/heads/{branch}"], cwd)
        return run(["git", "rev-parse", "FETCH_HEAD"], cwd).stdout.decode().strip()
    except GitError as exc:
        log.warning("Fetch failed: %s", exc)
        return None


def show(cwd: str, ref: str, path: str) -> bytes | None:
    """The file's repository bytes at ref (no checkout conversion).

    None only when the commit has no such file. When git fails for any other reason (a timeout, a missing object, a
    lock), GitError is raised: an unreadable file is never taken for an empty one, which could overwrite GitHub's
    records or hide a publication (audit C1).
    """
    result = run(["git", "show", f"{ref}:{path}"], cwd, check=False)
    if result.returncode == 0:
        return result.stdout
    listing = run(["git", "ls-tree", "-z", "--name-only", ref, "--", path], cwd)  # GitError when git fails here too
    if listing.stdout.strip(b"\0"):
        raise GitError(f"git show {path} failed: {safe(result.stderr)}")
    return None


def rev_parse(cwd: str, ref: str) -> str | None:
    result = run(["git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"], cwd, check=False)
    return result.stdout.decode().strip() if result.returncode == 0 else None


def blob_id(cwd: str, ref: str, path: str) -> str | None:
    result = run(["git", "rev-parse", "--verify", "-q", f"{ref}:{path}"], cwd, check=False)
    return result.stdout.decode().strip() if result.returncode == 0 else None


def is_ancestor(cwd: str, commit: str, tip: str) -> bool:
    return run(["git", "merge-base", "--is-ancestor", commit, tip], cwd, check=False).returncode == 0


def worktree_blob_id(cwd: str, path: str) -> str | None:
    """`git hash-object --no-filters`: the id of the file's exact bytes, with no conversion."""
    if not os.path.exists(os.path.join(cwd, path)):
        return None
    return run(["git", "hash-object", "--no-filters", "--", path], cwd).stdout.decode().strip()


def byte_clean(cwd: str, path: str = "ledger.json") -> bool:
    """C-42b: the working file's bytes are exactly HEAD's blob (an empty `git status` is not enough)."""
    return worktree_blob_id(cwd, path) == blob_id(cwd, "HEAD", path)


def commit_on(cwd: str, parent: str, files: dict[str, bytes], message: str, *, bot: bool = True) -> str:
    """A commit whose only parent is `parent`, with `files` replaced. Index and working tree are untouched."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        run(["git", "read-tree", parent], cwd, env=env)
        for path, data in sorted(files.items()):
            blob = run(["git", "hash-object", "-w", "--no-filters", "--stdin"], cwd, stdin=data, env=env).stdout.decode().strip()
            run(["git", "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}"], cwd, env=env)
        tree = run(["git", "write-tree"], cwd, env=env).stdout.decode().strip()
        return run(["git", "commit-tree", tree, "-p", parent, "-m", message], cwd, env=env, bot=bot).stdout.decode().strip()


# A lost race seen by the client ("non-fast-forward", "fetch first") or by the server's compare-and-swap (G44: real
# git reports a truly concurrent loser as "[remote rejected] (incorrect old value provided)").
_REJECTIONS = ("non-fast-forward", "fetch first")
_CAS_REJECTIONS = ("incorrect old value provided", "cannot lock ref")


def _definite_rejection(summary: str) -> bool:
    if any(r in summary for r in _REJECTIONS):
        return True
    return "[remote rejected]" in summary and any(r in summary for r in _CAS_REJECTIONS)


@dataclass(frozen=True)
class PushResult:
    kind: str  # OK, REJECTED or AMBIGUOUS
    detail: str = ""


def push(cwd: str, remote: str, commit: str, branch: str) -> PushResult:
    """Non-forced push of `commit` to the branch, classified from `--porcelain` output (rev 8 §4)."""
    try:
        result = run(["git", "push", "--porcelain", remote, f"{commit}:refs/heads/{branch}"], cwd, check=False)
    except GitError as exc:
        return PushResult(AMBIGUOUS, str(exc))
    out = result.stdout.decode("utf-8", "replace")
    target = f"refs/heads/{branch}"
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].endswith(":" + target):
            flag = parts[0]
            summary = parts[2] if len(parts) > 2 else ""
            if flag == "!" and _definite_rejection(summary):
                return PushResult(REJECTED, safe(summary))
            if flag in (" ", "*", "=") and result.returncode == 0:
                return PushResult(OK, safe(summary))
            return PushResult(AMBIGUOUS, safe(line))
    return PushResult(AMBIGUOUS, safe(result.stderr) or "no ref status")
