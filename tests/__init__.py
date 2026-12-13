"""Test-package setup: every test runs as a laptop run unless it says otherwise (audit H1).

On the GitHub runner the job's own variables (GITHUB_ACTIONS=true, the event, the run ID, the branch) reach the test
step. A test that did not set them would then take the GitHub-only paths (the checkpoint and the lesson claim push),
so the suite behaved differently there than on a laptop. They are removed here, once, before any test module is
imported; tests that need them set them explicitly (patch.dict), as the real-git tests already do.

As a second guard, real git refuses to push from any repository outside the system temp folder while tests run: no
test can ever push from the real checkout, whose remote is GitHub. The guard sits where git is actually executed
(gitops._default_runner), so tests that fake git's output entirely (the push classifier) are unaffected.
"""
import os
import tempfile

# GITHUB_EVENT_PATH and SCHEDULED_SLOT too (P1.2c): a test that sets GITHUB_EVENT_NAME must never read the runner's
# real event payload, or an external scheduler slot, by accident.
for _name in ("GITHUB_ACTIONS", "GITHUB_EVENT_NAME", "GITHUB_RUN_ID", "GITHUB_REF_NAME", "GITHUB_EVENT_PATH", "SCHEDULED_SLOT"):
    os.environ.pop(_name, None)

from autopost import gitops  # noqa: E402 - after the environment is cleaned

TEMP_ROOT = os.path.normcase(os.path.realpath(tempfile.gettempdir()))
_real_runner = gitops._default_runner


def inside_temp(path: str) -> bool:
    here = os.path.normcase(os.path.realpath(path))
    try:
        return os.path.commonpath([here, TEMP_ROOT]) == TEMP_ROOT
    except ValueError:  # another drive
        return False


def _guarded_runner(args, cwd, env, stdin, timeout):
    if len(args) > 1 and args[1] == "push" and not inside_temp(cwd):
        raise AssertionError(f"a test tried to push from {cwd}, which is outside the temp folder")
    return _real_runner(args, cwd, env, stdin, timeout)


gitops._default_runner = _guarded_runner  # GitFaults calls this one
if gitops.runner is _real_runner:
    gitops.runner = _guarded_runner
