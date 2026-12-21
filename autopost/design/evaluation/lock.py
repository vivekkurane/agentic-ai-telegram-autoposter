"""The experiment lock: only ONE live evaluation process may operate on the shared budget at a time.

`live-init`, every live stage (smoke, pilot, main) and `live-check` take this lock BEFORE they read or change anything in
the budget folder, and keep it until they return. If another process holds it, the command fails at once (it never waits)
with `experiment_locked`, having read and changed nothing.

How it works, and why a crash cannot leave a "stuck" or an "unsafe" lock:
* The lock is an operating-system lock on a file (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX), not the existence
  of a file. The operating system drops it the moment the holder exits, however it exits (normal return, an exception,
  `kill`, a crash, power loss of the process): no cleanup code has to run.
* The lock file is therefore never deleted and never trusted. A file left behind by a dead process holds no lock, so the
  next process acquires it; a file that LOOKS abandoned but whose lock is still held (the holder is alive) is refused. What
  the file says (pid, start time, command) is information for the error message only; it never decides anything.
* Whatever a dead holder left unfinished is handled by the budget, not by the lock: a call that was in flight is charged in
  full the next time the budget is opened, and the experiment halts (`interrupted_call`). The lock only guarantees that
  nobody else was running at the time and nobody will run in parallel now.
* Not re-entrant: a second lock object in the same process is refused too, so one process cannot run two stages at once.

The owner information is written after the lock is taken and cleared on a clean release, so information that is still there
when the lock is acquired means the previous holder did not end cleanly (`previous`). It holds a pid, a UTC start time and
a command label, never a key, a path or a value from the budget.

The lock lives next to the budget file. It must be on a local disk (the repository's git-ignored preview/ folder is); an OS
lock on a network share may not be honoured by other machines.
"""
from __future__ import annotations

import errno
import json
import os
import time

from .ledger import LedgerError

LOCK_FILE = "live_budget.lock"
_LOCK_OFFSET = 1 << 30  # Windows locks a byte range: lock one byte far beyond the text, so the info stays readable
_INFO_LIMIT = 2048
_CONTENTION = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK}

try:  # POSIX
    import fcntl
    msvcrt = None
except ImportError:  # Windows
    fcntl = None
    import msvcrt


def _try_lock(fd: int) -> None:
    """Take the exclusive lock without waiting; raise OSError if it is not available."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)


def _unlock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def _parse(raw: bytes) -> dict | None:
    """What a holder wrote, or None when the file is empty; {"unreadable": True} when it holds anything unusable."""
    text = raw.decode("utf-8", "replace").strip("\x00 \r\n\t")
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return {"unreadable": True}
    if not isinstance(data, dict):
        return {"unreadable": True}
    pid = data.get("pid")
    return {"pid": pid if isinstance(pid, int) and not isinstance(pid, bool) else None,
            "since": str(data.get("since", ""))[:32], "command": str(data.get("command", ""))[:60]}


def _describe(info: dict | None) -> str:
    if not info or info.get("unreadable"):
        return "another process"
    bits = []
    if info.get("pid"):
        bits.append(f"pid {info['pid']}")
    if info.get("since"):
        bits.append(f"since {info['since']}")
    if info.get("command"):
        bits.append(info["command"])
    return "process " + ", ".join(bits) if bits else "another process"


class ExperimentLock:
    """`with ExperimentLock(state_dir, "live stage smoke"):` or `acquire()` / `release()`. Never waits."""

    def __init__(self, state_dir: str, command: str = "", *, write_info: bool = True):
        self.state_dir, self.command, self.write_info = state_dir, command, write_info
        self.path = os.path.join(state_dir, LOCK_FILE)
        self.previous: dict | None = None  # what an earlier holder that did not end cleanly left in the file
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> "ExperimentLock":
        if self._fd is not None:
            raise LedgerError("experiment_locked", "this process already holds the experiment lock; only one live "
                                                   "evaluation operation runs at a time")
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        except OSError:
            raise LedgerError("lock_unavailable", "the experiment lock file cannot be opened, so nothing runs (the budget "
                                                  "was not read or changed)") from None
        try:
            _try_lock(fd)
        except OSError as exc:
            holder = self._read_info(fd)
            os.close(fd)
            if isinstance(exc, BlockingIOError) or exc.errno in _CONTENTION:
                raise LedgerError("experiment_locked", f"{_describe(holder)} holds the experiment lock: only one live "
                                                       "evaluation operation (live-init, a stage or live-check) runs at a "
                                                       "time. Wait for it to finish; nothing was read or changed.") from None
            raise LedgerError("lock_unavailable", "the experiment lock cannot be taken (the operating system refused), so "
                                                  "nothing runs; the budget was not read or changed") from None
        self._fd = fd
        self.previous = self._read_info(fd)
        if self.write_info:
            self._write_info(json.dumps({"pid": os.getpid(), "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                         "command": self.command}).encode("utf-8"))
        return self

    def release(self) -> None:
        """Release (also done by the OS if the process ends). Safe to call twice. The file is kept, never deleted."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if self.write_info:
                self._clear_info(fd)  # a clean end leaves no owner information behind
            _unlock(fd)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    # -- the owner information (informational only)
    def _read_info(self, fd: int) -> dict | None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            return _parse(os.read(fd, _INFO_LIMIT))
        except OSError:
            return {"unreadable": True}

    def _write_info(self, data: bytes) -> None:
        try:
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.ftruncate(self._fd, 0)
            os.write(self._fd, data)
        except OSError:
            pass  # the lock itself is what matters

    @staticmethod
    def _clear_info(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)

    def __enter__(self) -> "ExperimentLock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()
