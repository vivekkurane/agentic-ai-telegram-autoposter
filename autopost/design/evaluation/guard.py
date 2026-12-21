"""Execution-safety guards for the evaluation harness: what must be true before it runs and while it runs.

1. `check_environment(env)`: refuses to start when Telegram credentials or a production-workflow indicator is present.
   It looks ONLY at the names in UNSAFE_ENV (presence of a non-empty value, never printed) and reads nothing else:
   in particular no API key variable of any kind.
2. `forbidden_modules_loaded(...)`: refuses to start in a process that already imported a publishing path.
3. `NetworkGuard`: while active, name resolution and socket connections raise unless the host is in `allowed_hosts`.
   Every offline command uses an EMPTY allowlist, so nothing can leave the machine. Only the live runner (live.py) passes
   an allowlist, and it is `api.anthropic.com` alone. The address a listed host resolved to is allowed to be connected to
   (a connection is made to an address, not to a name); no other address is.
4. `safe_output_dir(path)`: artifacts may only be written under the repository's git-ignored `preview/` folder (or the
   system temporary folder, used by tests).
"""
from __future__ import annotations

import os
import socket
import sys
import tempfile
from typing import Iterable, Mapping

from ... import brand as B

# Presence of any of these means "this could be production": Telegram credentials and workflow / CI indicators.
UNSAFE_ENV = (
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHANNEL_ID", "ADMIN_CHAT_ID",
    "GITHUB_ACTIONS", "GITHUB_WORKFLOW", "GITHUB_RUN_ID", "GITHUB_EVENT_NAME", "CI",
)
_FALSE = ("", "0", "false", "no", "off")

# Importing any of these would put a publishing, approval, state or network-client path in the process.
FORBIDDEN_MODULES = (
    "main", "requests", "dotenv", "autopost.publisher", "autopost.approval", "autopost.ledger", "autopost.ledgerio",
    "autopost.config", "autopost.drafter", "autopost.gitops", "autopost.statefiles", "autopost.history",
    "autopost.sharing", "autopost.instagram", "autopost.poll", "autopost.alerts", "autopost.runalert",
)


class UnsafeEnvironment(RuntimeError):
    """The harness must not run here. The message never contains a value, only a variable or module name."""


def check_environment(env: Mapping[str, str]) -> None:
    """Raise UnsafeEnvironment when a Telegram credential or a workflow/CI indicator is set."""
    present = [name for name in UNSAFE_ENV if str(env.get(name) or "").strip().lower() not in _FALSE]
    if present:
        raise UnsafeEnvironment("refusing to run: unsafe environment variable(s) set: " + ", ".join(present)
                                + ". The evaluation harness only runs on a developer machine with no Telegram "
                                  "credentials and outside GitHub Actions or CI.")


def forbidden_modules_loaded(modules: Mapping[str, object] | None = None) -> list[str]:
    modules = sys.modules if modules is None else modules
    return [name for name in FORBIDDEN_MODULES if name in modules]


def check_modules(modules: Mapping[str, object] | None = None) -> None:
    loaded = forbidden_modules_loaded(modules)
    if loaded:
        raise UnsafeEnvironment("refusing to run: a publishing, approval or network-client module is already loaded: "
                                + ", ".join(loaded))


# ----- Output location ------------------------------------------------------------------------------------------------

def _inside(path: str, folder: str) -> bool:
    path, folder = os.path.realpath(path), os.path.realpath(folder)
    return os.path.commonpath([path, folder]) == folder


def safe_output_dir(path: str, *, root: str | None = None, temp: str | None = None) -> str:
    """The absolute path of an output folder under `<repo>/preview/` (git-ignored) or the temp folder; else an error.
    A folder at the top of preview/ itself, or anything that resolves outside it (.. or links), is refused."""
    root = root or B.ROOT
    preview, temp = os.path.join(root, "preview"), temp or tempfile.gettempdir()
    full = os.path.abspath(path)
    # Inside the repository only a folder below preview/ is allowed, even when the repository itself sits in the temp folder.
    bases = (preview,) if _inside(full, root) else (preview, temp)
    for base in bases:
        if _inside(full, base) and os.path.realpath(full) != os.path.realpath(base):
            return full
    raise UnsafeEnvironment("refusing to write outside preview/ (git-ignored) or the temp folder: " + str(path))


# ----- Network block --------------------------------------------------------------------------------------------------

class NetworkBlocked(OSError):
    """Raised by the guard in place of any name lookup or connection that is not allowed."""


class NetworkGuard:
    """While active (`with NetworkGuard():`), `socket.getaddrinfo`, `socket.create_connection` and `socket.socket.connect`
    raise NetworkBlocked unless the host is in `allowed_hosts` (default: none, so nothing can connect). Loopback-style
    unix sockets used by asyncio's self-pipe are not affected because only connect/lookup are guarded."""

    def __init__(self, allowed_hosts: Iterable[str] = ()):
        self.allowed = frozenset(h.lower() for h in allowed_hosts)
        self.blocked: list[str] = []
        self._ips: set[str] = set()  # addresses that an allowed host name resolved to during this guard
        self._saved: tuple | None = None

    def _host_ok(self, host: object) -> bool:
        return isinstance(host, str) and (host.lower() in self.allowed or host in self._ips)

    def _remember(self, answer: object) -> None:
        """Note the addresses an allowed name resolved to: the later connect() is made to one of them, not to the name."""
        try:
            for entry in answer:
                self._ips.add(str(entry[4][0]))
        except (TypeError, IndexError, KeyError):
            pass

    def __enter__(self) -> "NetworkGuard":
        guard = self
        real_getaddrinfo, real_create, real_connect = socket.getaddrinfo, socket.create_connection, socket.socket.connect
        real_connect_ex = socket.socket.connect_ex

        def getaddrinfo(host, *a, **k):
            if not guard._host_ok(host):
                guard.blocked.append(f"dns:{host}")
                raise NetworkBlocked(f"network blocked by the evaluation harness (lookup of {host!r})")
            answer = real_getaddrinfo(host, *a, **k)
            guard._remember(answer)
            return answer

        def create_connection(address, *a, **k):
            host = address[0] if isinstance(address, tuple) and address else address
            if not guard._host_ok(host):
                guard.blocked.append(f"connect:{host}")
                raise NetworkBlocked(f"network blocked by the evaluation harness (connection to {host!r})")
            return real_create(address, *a, **k)

        def connect(self_, address, *a, **k):
            host = address[0] if isinstance(address, tuple) and address else address
            if not guard._host_ok(host):
                guard.blocked.append(f"connect:{host}")
                raise NetworkBlocked(f"network blocked by the evaluation harness (connection to {host!r})")
            return real_connect(self_, address, *a, **k)

        def connect_ex(self_, address, *a, **k):
            host = address[0] if isinstance(address, tuple) and address else address
            if not guard._host_ok(host):
                guard.blocked.append(f"connect:{host}")
                raise NetworkBlocked(f"network blocked by the evaluation harness (connection to {host!r})")
            return real_connect_ex(self_, address, *a, **k)

        self._saved = (real_getaddrinfo, real_create, real_connect, real_connect_ex)
        socket.getaddrinfo, socket.create_connection, socket.socket.connect = getaddrinfo, create_connection, connect
        socket.socket.connect_ex = connect_ex
        return self

    def __exit__(self, *exc) -> None:
        if self._saved:
            socket.getaddrinfo, socket.create_connection, socket.socket.connect, socket.socket.connect_ex = self._saved
            self._saved = None
            self._ips.clear()
