"""Python 3.12 is the project's only supported version (the standardisation of 2026-12).

Static text checks only: they read .python-version, the workflow files and two docs. Nothing here imports yaml, starts
a process, touches the network or runs a workflow. A job that uses the runner's system `python3` (the gate job, the
watchdog) has no `setup-python` step on purpose and is NOT required to have one; only a job that does call
`actions/setup-python` must ask for 3.12.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
VERSION = "3.12"


def text(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def workflow_files():
    return sorted(WORKFLOWS.glob("*.yml"))


def jobs(workflow: str) -> dict[str, str]:
    """Job name -> its text, taken from the two-space-indented keys below `jobs:`."""
    body = workflow.split("\njobs:\n", 1)[1]
    parts = re.split(r"(?m)^  ([A-Za-z0-9_-]+):\s*$", body)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts), 2)}


def versions(chunk: str) -> list[str]:
    return re.findall(r"(?m)^\s*python-version:\s*[\"']?([^\"'\s#]+)", chunk)


class PythonVersionFileTests(unittest.TestCase):
    def test_python_version_file_says_3_12(self):
        self.assertEqual(text(ROOT / ".python-version").strip(), VERSION)

    def test_the_docs_name_3_12_and_no_other_version(self):
        for name in ("REQUIREMENTS.md", "README.md"):
            doc = text(ROOT / name)
            self.assertIn(f"Python {VERSION}", doc, name)
            self.assertNotRegex(doc, r"Python 3\.(?!12\b)\d+", name)


class WorkflowVersionTests(unittest.TestCase):
    def test_every_configured_python_version_is_3_12(self):
        found = {}
        for path in workflow_files():
            found[path.name] = versions(text(path))
        self.assertTrue(any(found.values()), "no python-version configured anywhere")
        for name, values in found.items():
            for value in values:
                self.assertEqual(value, VERSION, name)

    def test_no_workflow_uses_a_python_version_matrix(self):
        for path in workflow_files():
            self.assertNotRegex(text(path), r"(?m)^\s*(matrix|python-version):\s*\[", path.name)
            self.assertNotIn("strategy:", text(path), path.name)

    def test_any_job_that_calls_setup_python_asks_for_3_12(self):
        checked = 0
        for path in workflow_files():
            for name, job in jobs(text(path)).items():
                uses = re.findall(r"(?m)^\s*-?\s*uses:\s*actions/setup-python@\S+", job)
                if not uses:
                    continue  # a system-Python job: allowed, and not required to have one
                checked += 1
                self.assertEqual(len(uses), len(versions(job)), f"{path.name}:{name}")
                self.assertEqual(set(versions(job)), {VERSION}, f"{path.name}:{name}")
        self.assertEqual(checked, 2)  # autopost.yml `post` and tests.yml `test`

    def test_the_publishing_job_runs_on_3_12(self):
        post = jobs(text(WORKFLOWS / "autopost.yml"))["post"]
        self.assertEqual(versions(post), [VERSION])
        self.assertIn("python -m unittest discover", post)

    def test_system_python_jobs_do_not_need_setup_python(self):
        gate = jobs(text(WORKFLOWS / "autopost.yml"))["gate"]
        self.assertNotIn("setup-python", gate)
        self.assertIn("python3 -m autopost.eventgate", gate)
        watchdog = text(WORKFLOWS / "autopost-watchdog.yml")
        self.assertNotIn("setup-python", watchdog)
        self.assertIn("python3 -m autopost.runalert --watchdog", watchdog)
        self.assertEqual(versions(gate) + versions(watchdog), [])


class TestsWorkflowIsTestOnlyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.wf = text(WORKFLOWS / "tests.yml")
        cls.code = re.sub(r"(?m)#.*$", "", cls.wf)  # the explanatory comments are not configuration
        cls.job = jobs(cls.wf)["test"]
        cls.head = cls.wf.split("\njobs:\n", 1)[0]

    def test_triggers_are_push_to_non_main_branches_and_manual_only(self):
        triggers = re.search(r"(?ms)^on:\n(.*?)(?=^\S)", self.head).group(1)
        self.assertEqual(re.findall(r"(?m)^  ([a-z_]+):", triggers), ["push", "workflow_dispatch"])
        self.assertIn("branches-ignore: [main]", triggers)
        for forbidden in ("schedule", "workflow_run", "pull_request", "repository_dispatch"):
            self.assertNotIn(forbidden, self.code)

    def test_permissions_are_read_only(self):
        block = re.search(r"(?ms)^permissions:\n(.*?)(?=^\S)", self.head).group(1)
        self.assertEqual(re.findall(r"(?m)^  ([a-z-]+): (\S+)", block), [("contents", "read")])
        self.assertNotIn("write", self.code)

    def test_it_has_no_secrets_and_cannot_publish(self):
        for forbidden in ("secrets.", "github.token", "GITHUB_TOKEN", "TELEGRAM", "ANTHROPIC", "TAVILY", "CLOUDFLARE",
                          "ADMIN_CHAT_ID", "main.py", "autopost.runalert", "git push", "git commit"):
            self.assertNotIn(forbidden, self.code, forbidden)
        self.assertNotRegex(self.code, r"\bgh\b")
        self.assertNotIn("env:", self.code)

    def test_it_never_shares_the_publishing_queue(self):
        group = re.search(r"(?m)^  group: (.+)$", self.head).group(1)
        self.assertTrue(group.startswith("tests-"))
        self.assertNotIn("autopost", group)
        self.assertIn("cancel-in-progress: true", self.head)

    def test_it_runs_the_full_suite_on_3_12(self):
        self.assertEqual(versions(self.job), [VERSION])
        self.assertIn("python -m unittest discover", self.job)
        self.assertIn("pip install -r requirements.txt", self.job)
        self.assertIn("persist-credentials: false", self.job)
        self.assertIn("timeout-minutes:", self.job)


class DependencyPolicyTests(unittest.TestCase):
    def test_no_constraints_file_was_introduced(self):
        self.assertFalse((ROOT / "constraints.txt").exists())


if __name__ == "__main__":
    unittest.main()
