"""The experiment lock (evaluation/lock.py): one live evaluation process at a time on the shared budget.

Contention is tested with REAL separate processes (subprocess) holding the operating-system lock; no network, no API call,
no key. The helper scripts import only the lock (and `live` for the init race); they never build a client.
"""
import ast
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from decimal import Decimal
from unittest import mock

from autopost.design.evaluation import budget_store as BS
from autopost.design.evaluation import cli, ledger as L, live, runner
from autopost.design.evaluation.lock import LOCK_FILE, ExperimentLock
from tests.test_design_evaluation_live import (EVAL_KEY, GOOD_ENV, PKG, ROOT, Factory, LiveBase, read_text)

HOLDER = """
import sys
from autopost.design.evaluation.lock import ExperimentLock
lock = ExperimentLock(sys.argv[1], "child holder")
lock.acquire()
import os
print("LOCKED", os.getpid(), flush=True)  # the real interpreter's pid (a venv launcher may sit in between)
sys.stdin.readline()
lock.release()
print("RELEASED", flush=True)
"""

RACER = """
import sys, time
from autopost.design.evaluation.lock import ExperimentLock
from autopost.design.evaluation.ledger import LedgerError
time.sleep(max(0.0, float(sys.argv[2]) - time.time()))
lock = ExperimentLock(sys.argv[1], "racer " + sys.argv[4])
try:
    lock.acquire()
except LedgerError as exc:
    print("BLOCKED " + exc.code, flush=True)
    sys.exit(0)
print("WON", flush=True)
time.sleep(float(sys.argv[3]))
lock.release()
"""

INITIALISER = """
import sys, time
from autopost.design.evaluation import live
time.sleep(max(0.0, float(sys.argv[2]) - time.time()))
code = live.init(say=lambda text: print("SAID " + text.split(":")[0][:40], flush=True), state_dir=sys.argv[1])
print("CODE", code, flush=True)
"""


def child_env() -> dict:
    return {k: v for k, v in os.environ.items() if k.upper() not in {"ANTHROPIC_EVAL_API_KEY"}}


def spawn(code: str, *argv: str) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code, *argv], cwd=ROOT, env=child_env(), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


class Holder:
    """A separate process that holds the experiment lock until told to let go (or killed)."""

    def __init__(self, test: unittest.TestCase, state: str):
        self.proc = spawn(HOLDER, state)
        test.addCleanup(self.stop)
        line = self.proc.stdout.readline().split()
        if len(line) != 2 or line[0] != "LOCKED":
            raise AssertionError(f"the holder process did not take the lock: {line!r} {self.proc.stderr.read()[-400:]}")
        self.pid = int(line[1])

    def release(self) -> str:
        self.proc.stdin.write("go\n")
        self.proc.stdin.flush()
        return self.proc.stdout.readline().strip()

    def kill(self) -> None:
        self.proc.kill()
        try:
            os.kill(self.pid, signal.SIGTERM)  # the interpreter itself, if a launcher sat in between
        except OSError:
            pass
        self.proc.wait(timeout=30)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.kill()
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except OSError:
                pass


class TempState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="evallock-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, "_state")

    def lock_path(self) -> str:
        return os.path.join(self.state, LOCK_FILE)


# ----- The lock on its own -------------------------------------------------------------------------------------------

class LockUnitTests(TempState):
    def test_it_is_taken_and_released_and_the_file_is_kept(self):
        lock = ExperimentLock(self.state, "unit")
        self.assertFalse(lock.held)
        lock.acquire()
        self.assertTrue(lock.held)
        self.assertTrue(os.path.exists(self.lock_path()))
        lock.release()
        self.assertFalse(lock.held)
        self.assertTrue(os.path.exists(self.lock_path()))  # never deleted: a deleted lock file is a race
        ExperimentLock(self.state).acquire().release()  # and free again
        lock.release()  # releasing twice is harmless

    def test_a_second_holder_in_the_same_process_is_refused_at_once_with_a_clear_error(self):
        with ExperimentLock(self.state, "first"):
            started = time.monotonic()
            with self.assertRaises(L.LedgerError) as cm:
                ExperimentLock(self.state, "second").acquire()
            self.assertLess(time.monotonic() - started, 2.0)  # it never waits
            self.assertEqual(cm.exception.code, "experiment_locked")
            self.assertIn(f"pid {os.getpid()}", str(cm.exception))
            self.assertIn("only one live evaluation operation", str(cm.exception))
            self.assertIn("nothing was read or changed", str(cm.exception))
        ExperimentLock(self.state).acquire().release()

    def test_the_same_lock_object_cannot_be_taken_twice(self):
        lock = ExperimentLock(self.state, "x").acquire()
        self.addCleanup(lock.release)
        with self.assertRaises(L.LedgerError) as cm:
            lock.acquire()
        self.assertEqual(cm.exception.code, "experiment_locked")
        self.assertTrue(lock.held)  # the refusal did not drop the lock it already had

    def test_it_is_released_when_the_block_raises(self):
        with self.assertRaises(RuntimeError):
            with ExperimentLock(self.state, "x"):
                raise RuntimeError("boom")
        ExperimentLock(self.state).acquire().release()

    def test_it_is_released_on_keyboard_interrupt_too(self):
        with self.assertRaises(KeyboardInterrupt):
            with ExperimentLock(self.state, "x"):
                raise KeyboardInterrupt
        ExperimentLock(self.state).acquire().release()

    def test_a_refused_attempt_leaves_the_holders_information_and_the_lock_alone(self):
        with ExperimentLock(self.state, "holder command"):
            before = read_text(self.lock_path())
            for _ in range(3):
                with self.assertRaises(L.LedgerError):
                    ExperimentLock(self.state, "intruder").acquire()
            self.assertEqual(read_text(self.lock_path()), before)
            info = json.loads(before)
            self.assertEqual((info["pid"], info["command"]), (os.getpid(), "holder command"))
        with self.assertRaises(L.LedgerError):  # still refused while held, even after the intruders left
            with ExperimentLock(self.state, "holder again"):
                ExperimentLock(self.state, "intruder").acquire()

    def test_the_owner_information_holds_only_a_pid_a_time_and_a_label(self):
        with ExperimentLock(self.state, "live stage smoke"):
            info = json.loads(read_text(self.lock_path()))
        self.assertEqual(set(info), {"pid", "since", "command"})
        self.assertRegex(info["since"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_a_clean_release_leaves_no_owner_information_so_nothing_looks_stale(self):
        with ExperimentLock(self.state, "x") as lock:
            self.assertIsNone(lock.previous)
        self.assertEqual(read_text(self.lock_path()), "")
        with ExperimentLock(self.state, "y") as again:
            self.assertIsNone(again.previous)

    def test_a_read_only_holder_writes_no_information(self):
        with ExperimentLock(self.state, "live-check", write_info=False):
            self.assertEqual(read_text(self.lock_path()), "")
            with self.assertRaises(L.LedgerError) as cm:
                ExperimentLock(self.state, "other").acquire()
            self.assertIn("another process holds", str(cm.exception))  # no owner information was written to name

    def test_an_unopenable_lock_fails_closed(self):
        os.makedirs(self.lock_path())  # a directory where the lock file should be
        with self.assertRaises(L.LedgerError) as cm:
            ExperimentLock(self.state).acquire()
        self.assertEqual(cm.exception.code, "lock_unavailable")
        self.assertIn("nothing runs", str(cm.exception))


# ----- Stale locks ---------------------------------------------------------------------------------------------------

class StaleLockTests(TempState):
    def write_lock_file(self, content: str) -> None:
        os.makedirs(self.state, exist_ok=True)
        with open(self.lock_path(), "w", encoding="utf-8") as fh:
            fh.write(content)

    def test_a_leftover_file_from_a_dead_process_is_reused_and_reported_as_previous(self):
        self.write_lock_file(json.dumps({"pid": 2147483, "since": "2026-01-01T00:00:00Z", "command": "live stage pilot"}))
        with ExperimentLock(self.state, "next") as lock:
            self.assertEqual(lock.previous["pid"], 2147483)
            self.assertEqual(lock.previous["command"], "live stage pilot")
            self.assertEqual(json.loads(read_text(self.lock_path()))["pid"], os.getpid())  # the new owner replaced it

    def test_garbage_empty_or_odd_leftovers_never_block_and_never_crash(self):
        for content in ("", "\x00\x00\x00", "{ not json", "[]", "null", "12", '{"pid": "x", "since": 5}', '{"pid": true}',
                        "x" * 100000):
            with self.subTest(content=content[:20]):
                self.write_lock_file(content)
                with ExperimentLock(self.state, "next") as lock:
                    self.assertEqual(bool(lock.previous), bool(content.strip("\x00 \r\n\t")))

    def test_the_pid_in_the_file_decides_nothing(self):
        # a file naming THIS live process does not make the lock ours or anyone's: only the operating-system lock counts
        self.write_lock_file(json.dumps({"pid": os.getpid(), "since": "2026-01-01T00:00:00Z", "command": "ghost"}))
        with ExperimentLock(self.state, "real") as lock:
            self.assertEqual(lock.previous["pid"], os.getpid())

    def test_a_file_that_names_a_dead_process_cannot_override_a_lock_that_is_held(self):
        holder = Holder(self, self.state)
        with open(self.lock_path(), "r+", encoding="utf-8") as fh:  # tamper with the information while the lock is held
            fh.truncate(0)
            fh.write(json.dumps({"pid": 2147483, "since": "2020-01-01T00:00:00Z", "command": "dead"}))
        with self.assertRaises(L.LedgerError) as cm:
            ExperimentLock(self.state, "intruder").acquire()
        self.assertEqual(cm.exception.code, "experiment_locked")
        holder.kill()

    def test_a_killed_holder_cannot_leave_the_lock_stuck_but_is_reported(self):
        holder = Holder(self, self.state)
        pid = holder.pid
        with self.assertRaises(L.LedgerError):
            ExperimentLock(self.state, "while alive").acquire()
        holder.kill()  # no release code runs: a hard kill
        with ExperimentLock(self.state, "after the kill") as lock:  # the operating system freed it
            self.assertEqual(lock.previous["pid"], pid)
            self.assertEqual(lock.previous["command"], "child holder")  # the unclean end is visible

    def test_a_clean_child_exit_leaves_nothing_behind(self):
        holder = Holder(self, self.state)
        self.assertEqual(holder.release(), "RELEASED")
        holder.proc.wait(timeout=30)
        with ExperimentLock(self.state, "after") as lock:
            self.assertIsNone(lock.previous)


# ----- Simultaneous processes ----------------------------------------------------------------------------------------

class SimultaneousProcessTests(TempState):
    def test_a_lock_held_by_another_process_refuses_at_once_with_that_process_named(self):
        holder = Holder(self, self.state)
        started = time.monotonic()
        with self.assertRaises(L.LedgerError) as cm:
            ExperimentLock(self.state, "mine").acquire()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(cm.exception.code, "experiment_locked")
        self.assertIn(f"pid {holder.pid}", str(cm.exception))
        self.assertIn("child holder", str(cm.exception))
        self.assertEqual(holder.release(), "RELEASED")
        holder.proc.wait(timeout=30)
        ExperimentLock(self.state, "mine").acquire().release()  # free once the other process let go

    def test_exactly_one_of_several_simultaneous_processes_gets_the_lock(self):
        start = time.time() + 8.0  # everyone tries at the same moment, after they have all started
        procs = [spawn(RACER, self.state, repr(start), "6.0", str(i)) for i in range(4)]
        outputs = []
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err[-500:])
            outputs.append(out.strip())
        self.assertEqual(sorted(o.split()[0] for o in outputs), ["BLOCKED", "BLOCKED", "BLOCKED", "WON"], outputs)
        self.assertTrue(all(o.endswith("experiment_locked") for o in outputs if o.startswith("BLOCKED")))
        ExperimentLock(self.state).acquire().release()

    def test_two_simultaneous_live_inits_create_the_budget_exactly_once(self):
        start = time.time() + 5.0
        procs = [spawn(INITIALISER, self.state, repr(start)) for _ in range(3)]
        codes = []
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err[-500:])
            codes.append(int(out.strip().splitlines()[-1].split()[1]))
        self.assertEqual(sorted(codes), [live.EXIT_OK, live.EXIT_REFUSED, live.EXIT_REFUSED])
        state = BS.BudgetStore.inspect(self.state)  # one valid budget, untouched by the losers
        self.assertEqual((state.spent, state.halt, state.effort), (Decimal(0), "", ""))


# ----- Every live command goes through the lock ----------------------------------------------------------------------

class LiveCommandLockTests(LiveBase):
    def test_no_stage_can_start_while_another_process_holds_the_lock(self):
        holder = Holder(self, self.state)
        budget_before = read_text(self.store_path())
        for stage in ("smoke", "pilot", "main"):
            for effort in ("low", "high", None):
                factory = Factory()
                started = time.monotonic()
                self.lines.clear()
                self.assertEqual(self.run_live(stage, factory=factory, effort=effort), live.EXIT_REFUSED, stage)
                self.assertLess(time.monotonic() - started, 5.0)
                self.assertEqual(factory.calls, [])  # no client was built, let alone a request made
                self.assertIn("experiment_locked", self.text())
                self.assertIn(f"pid {holder.pid}", self.text())
        self.assertEqual(read_text(self.store_path()), budget_before)  # the budget was not read-modified-written
        self.assertFalse(os.path.exists(os.path.join(self.out, "ledger.json")))  # nor was the folder touched
        self.assertNotIn(EVAL_KEY, self.text())

    def test_live_init_and_live_check_are_refused_while_a_stage_holds_the_lock(self):
        holder = Holder(self, self.state)
        lines: list[str] = []
        self.assertEqual(live.init(say=lines.append, state_dir=self.state), live.EXIT_REFUSED)
        self.assertEqual(live.check(GOOD_ENV, say=lines.append, state_dir=self.state), live.EXIT_REFUSED)
        self.assertEqual(sum("experiment_locked" in line for line in lines), 2)
        self.assertTrue(all(f"pid {holder.pid}" in line for line in lines))
        self.assertTrue(all("NOT ready" in line for line in lines if line.startswith("live evaluation")))

    def test_the_command_line_entries_are_refused_too(self):
        Holder(self, self.state)
        for argv in (["live-init"], ["live-check"], ["live", "--stage", "smoke", "--confirm-spend", "--out", self.out]):
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf), mock.patch.object(live, "build_client",
                                                                   side_effect=AssertionError("a client was built")):
                code = cli.main(argv, GOOD_ENV)
            self.assertEqual(code, live.EXIT_REFUSED, argv)
            self.assertIn("experiment_locked", buf.getvalue())

    def test_the_lock_is_taken_before_the_budget_is_read(self):
        order = []
        real_open, real_lock = BS.BudgetStore.open, ExperimentLock.acquire

        def spy_open(state_dir):
            order.append("budget_open")
            return real_open(state_dir)

        def spy_acquire(self_):
            order.append("lock")
            return real_lock(self_)

        with mock.patch.object(BS.BudgetStore, "open", staticmethod(spy_open)), \
                mock.patch.object(ExperimentLock, "acquire", spy_acquire):
            self.assertEqual(self.run_live("smoke"), live.EXIT_OK, self.text())
        self.assertEqual(order[:2], ["lock", "budget_open"])

    def test_the_budget_is_read_and_changed_only_while_the_lock_is_held(self):
        held_during = []

        def spy(name):
            real = getattr(BS.BudgetStore, name)

            def wrapper(self_, *a, **k):
                held_during.append((name, self.probe_is_locked()))
                return real(self_, *a, **k)
            return wrapper

        mutators = ("reserve", "settle", "release", "stop", "acknowledge_review", "pin_effort", "refresh")
        with mock.patch.multiple(BS.BudgetStore, **{n: spy(n) for n in mutators}):
            self.assertEqual(self.run_live("smoke"), live.EXIT_OK, self.text())
        self.assertTrue(held_during)
        self.assertTrue(all(locked for _name, locked in held_during), held_during)
        self.assertIn("reserve", {n for n, _ in held_during})

    def probe_is_locked(self) -> bool:
        """True when somebody holds the lock right now (from inside the command, so it must be the command)."""
        try:
            ExperimentLock(self.state, "probe", write_info=False).acquire().release()
        except L.LedgerError as exc:
            return exc.code == "experiment_locked"
        return False

    def test_the_lock_is_released_after_every_kind_of_ending(self):
        # a clean stage
        self.assertEqual(self.run_live("smoke"), live.EXIT_OK)
        self.assertFalse(self.probe_is_locked())
        # a refusal (stage repeated)
        self.assertEqual(self.run_live("smoke"), live.EXIT_REFUSED)
        self.assertFalse(self.probe_is_locked())
        # an unexpected error
        with mock.patch.object(runner.Experiment, "run_stage", side_effect=ValueError("boom")):
            self.assertEqual(self.run_live("pilot"), live.EXIT_UNEXPECTED)
        self.assertFalse(self.probe_is_locked())
        # a configuration refusal that happens after the lock would be taken (a bad effort)
        self.assertEqual(self.run_live("pilot", effort="high", factory=Factory()), live.EXIT_REFUSED)
        self.assertFalse(self.probe_is_locked())
        # a crash with a call in flight
        with mock.patch.object(runner.DesignStep, "apply", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_live("pilot", effort="low", factory=Factory())
        self.assertFalse(self.probe_is_locked())
        # a missing budget, live-init and live-check
        os.remove(self.store_path())
        self.assertEqual(self.run_live("smoke"), live.EXIT_REFUSED)
        self.assertFalse(self.probe_is_locked())
        self.assertEqual(live.init(say=lambda t: None, state_dir=self.state), live.EXIT_REFUSED)  # live ledgers exist
        self.assertFalse(self.probe_is_locked())
        self.assertEqual(live.check(GOOD_ENV, say=lambda t: None, state_dir=self.state), live.EXIT_REFUSED)
        self.assertFalse(self.probe_is_locked())

    def test_a_process_that_dies_during_a_stage_leaves_a_lock_the_next_run_can_take_and_the_budget_handles_the_call(self):
        # simulate the dead holder: a pending call in the budget and owner information in the lock file
        self.store.reserve("T01", Decimal("0.0321"))
        with open(os.path.join(self.state, LOCK_FILE), "w", encoding="utf-8") as fh:
            json.dump({"pid": 2147483, "since": "2026-01-01T00:00:00Z", "command": "live stage smoke"}, fh)
        factory = Factory()
        self.assertEqual(self.run_live("smoke", factory=factory), live.EXIT_REFUSED)
        self.assertIn("did not end cleanly", self.text())
        self.assertEqual(self.budget().halt, "interrupted_call")  # charged in full, and everything halts
        self.assertEqual(self.budget().spent, Decimal("0.0321"))
        self.assertEqual(factory.client.sent, 0)

    def test_a_live_stage_never_runs_while_a_killed_holders_in_flight_call_is_unresolved(self):
        holder = Holder(self, self.state)
        self.store.reserve("T01", Decimal("0.0321"))  # what the holder would have written before its request
        holder.kill()
        factory = Factory()
        self.assertEqual(self.run_live("smoke", factory=factory), live.EXIT_REFUSED)
        self.assertEqual(factory.client.sent, 0)
        self.assertEqual(self.budget().halt, "interrupted_call")

    def test_budget_limits_and_the_effort_pin_are_unchanged_by_the_lock(self):
        self.assertEqual(self.run_live("smoke", effort="medium"), live.EXIT_OK)
        state = self.budget()
        self.assertEqual((state.ceiling, state.review_at, state.effort), (Decimal("1.00"), Decimal("0.60"), "medium"))
        self.assertEqual(self.run_live("pilot", effort="low", factory=Factory()), live.EXIT_REFUSED)  # the pin still holds
        self.assertIn("effort_mismatch", self.text())

    def test_live_check_creates_no_owner_information_and_does_not_change_the_budget(self):
        before = read_text(self.store_path())
        lines: list[str] = []
        self.assertEqual(live.check(GOOD_ENV, say=lines.append, state_dir=self.state), live.EXIT_OK)
        self.assertEqual(read_text(self.store_path()), before)
        self.assertEqual(read_text(os.path.join(self.state, LOCK_FILE)), "")
        self.assertFalse(self.probe_is_locked())


# ----- Offline behaviour and wiring ----------------------------------------------------------------------------------

class OfflineAndWiringTests(LiveBase):
    def test_offline_commands_never_touch_the_lock_or_the_budget_folder(self):
        before = sorted(os.listdir(self.state))
        out = self.folder()
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.main(["simulate", "--out", out, "--stage", "smoke"], {"PATH": "x"}), 0)
            self.assertEqual(cli.main(["plan", "--out", os.path.join(self.tmp, "plan")], {"PATH": "x"}), 0)
            self.assertEqual(cli.main(["check"], {"PATH": "x"}), 0)
        self.assertEqual(sorted(os.listdir(self.state)), before)
        self.assertFalse(os.path.exists(os.path.join(self.state, LOCK_FILE)))
        self.assertFalse(os.path.exists(os.path.join(out, LOCK_FILE)))

    def test_offline_commands_work_while_another_process_holds_the_live_lock(self):
        Holder(self, self.state)
        out = self.folder()
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.main(["simulate", "--out", out, "--stage", "smoke"], {"PATH": "x"}), 0)

    def test_the_offline_modules_do_not_import_the_lock(self):
        for name in sorted(os.listdir(PKG)):
            if name.endswith(".py") and name not in ("live.py", "lock.py"):
                tree = ast.parse(read_text(os.path.join(PKG, name)))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        self.assertNotEqual(node.module, "lock", name)
                        self.assertNotIn("lock", [a.name for a in node.names], name)

    def test_live_py_takes_the_lock_before_every_budget_access(self):
        tree = ast.parse(read_text(os.path.join(PKG, "live.py")))
        for fn in (f for f in tree.body if isinstance(f, ast.FunctionDef) and f.name in ("run", "init", "check")):
            lock_line, budget_lines = None, []
            for node in ast.walk(fn):
                if isinstance(node, ast.Call):
                    name = ast.unparse(node.func)
                    if name == "ExperimentLock" and lock_line is None:
                        lock_line = node.lineno
                    if name in ("BudgetStore.open", "BudgetStore.create", "BudgetStore.inspect"):
                        budget_lines.append(node.lineno)
            self.assertIsNotNone(lock_line, fn.name)
            self.assertTrue(budget_lines, fn.name)
            self.assertTrue(all(lock_line < line for line in budget_lines), fn.name)

    def test_nothing_else_in_the_package_opens_the_budget_store(self):
        for name in sorted(os.listdir(PKG)):
            if name.endswith(".py") and name not in ("live.py", "budget_store.py"):
                src = read_text(os.path.join(PKG, name))
                self.assertNotIn("BudgetStore.open", src, name)
                self.assertNotIn("BudgetStore.create", src, name)

    def test_the_lock_file_never_holds_a_key_and_is_in_the_leak_scan(self):
        with ExperimentLock(self.state, "live stage smoke"):
            self.assertNotIn(EVAL_KEY, read_text(os.path.join(self.state, LOCK_FILE)))
        with open(os.path.join(self.state, LOCK_FILE), "w", encoding="utf-8") as fh:
            fh.write("planted " + EVAL_KEY)
        self.assertEqual(live._scan(self.out, self.state, EVAL_KEY), [os.path.join("(budget)", LOCK_FILE)])


if __name__ == "__main__":
    unittest.main()
