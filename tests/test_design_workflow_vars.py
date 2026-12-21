"""The Autopost workflow passes the two Creative Director switches through, and both stay OFF unless a repository variable is
set to true.

This reads `.github/workflows/autopost.yml` as text (no YAML library is installed) and checks:
  * exactly one place passes each switch: the "Generate and publish post" step, from `vars.<NAME> || 'false'`;
  * nothing else can turn them on: no secret, no literal true, no dispatch input, no other workflow, no other step or job;
  * an unset (or blank, or false) variable reaches `main.py` as a value the real parser treats as OFF, in a dry and a live run;
  * the existing approval, dry-run and secret safeguards in that step are still there.

Nothing here runs a workflow, sets a repository variable, calls Anthropic or sends a Telegram message.
"""
import os
import re
import unittest
from unittest import mock

from autopost.design import design_step as S

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
FLAGS = ("DESIGN_ENGINE", "DESIGN_ENGINE_LIVE")
POST_STEP = "Generate and publish post"


def read_workflow(name: str = "autopost.yml") -> str:
    with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as fh:
        return fh.read().replace("\r\n", "\n")


def jobs(text: str) -> dict[str, str]:
    """Job name -> its text (jobs are the two-space-indented keys under `jobs:`)."""
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([a-z_-]+):\n", body, flags=re.M)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts), 2)}


def steps(job_text: str) -> dict[str, str]:
    """Step label (its `name:`, else its `uses:`) -> its text. A step starts at a six-space `- `."""
    out: dict[str, str] = {}
    for chunk in re.split(r"^      - ", job_text, flags=re.M)[1:]:
        label = re.match(r"(?:name|uses): *(.+)", chunk)
        out[label.group(1).strip() if label else chunk.splitlines()[0]] = chunk
    return out


def env_lines(step_text: str, key: str) -> list[str]:
    return re.findall(rf"^ +{key}: *(.*)$", step_text, flags=re.M)


def resolve(expression: str, variable: str | None) -> str:
    """What GitHub gives the env var for `${{ vars.X || 'false' }}` when the repository variable is `variable` (None = unset).
    An unset variable is the empty string, which is falsy, so the right-hand side is used."""
    match = re.fullmatch(r"\$\{\{ vars\.([A-Z_]+) \|\| '([^']*)' \}\}", expression.strip())
    assert match, f"not the expected passthrough expression: {expression!r}"
    return variable if variable else match.group(2)


class PassthroughTests(unittest.TestCase):
    def setUp(self):
        self.text = read_workflow()
        self.job_map = jobs(self.text)
        self.post_steps = steps(self.job_map["post"])

    def test_each_switch_is_passed_once_in_the_posting_step_from_a_repository_variable_defaulting_to_false(self):
        step = self.post_steps[POST_STEP]
        for flag in FLAGS:
            self.assertEqual(env_lines(step, flag), ["${{ vars.%s || 'false' }}" % flag], flag)
            self.assertEqual(len(re.findall(rf"^ +{flag}:", self.text, flags=re.M)), 1, flag)

    def test_no_other_design_setting_is_passed(self):
        names = set(re.findall(r"^ +(DESIGN_[A-Z_]+):", self.text, flags=re.M))
        self.assertEqual(names, set(FLAGS))

    def test_only_the_posting_step_sees_the_switches(self):
        for job, text in self.job_map.items():
            for label, step in steps(text).items():
                holds = [flag for flag in FLAGS if env_lines(step, flag)]
                if (job, label) == ("post", POST_STEP):
                    self.assertEqual(holds, list(FLAGS))
                else:
                    self.assertEqual(holds, [], f"{job}/{label} must not see the Director switches")
        self.assertEqual(env_lines(self.job_map["gate"], "DESIGN_ENGINE"), [])
        for label in ("Run tests", "Install dependencies", "Save history, ledger and subscriber log"):
            self.assertIn(label, self.post_steps)

    def test_nothing_but_a_repository_variable_can_turn_them_on(self):
        step = self.post_steps[POST_STEP]
        for flag in FLAGS:
            value = env_lines(step, flag)[0]
            self.assertNotIn("secrets.", value)
            self.assertNotIn("inputs.", value, "a manual run must not be able to switch the Director on")
            self.assertNotIn("github.event", value)
            self.assertNotRegex(value, r"(?i)'(true|1|yes|on)'")
        # no dispatch input mentions the Director
        self.assertNotRegex(self.text.split("permissions:", 1)[0], r"(?i)design")

    def test_the_other_workflows_do_not_mention_the_switches(self):
        for name in os.listdir(WORKFLOWS):
            if name.endswith(".yml") and name != "autopost.yml":
                self.assertNotIn("DESIGN_", read_workflow(name), name)

    def test_the_pass_through_adds_no_step_and_no_new_secret(self):
        self.assertEqual(set(re.findall(r"secrets\.([A-Z0-9_]+)", self.text)),
                         {"ANTHROPIC_API_KEY", "TAVILY_API_KEY", "TAVILY_API_KEY_2", "TELEGRAM_BOT_TOKEN",
                          "TELEGRAM_CHANNEL_ID", "ADMIN_CHAT_ID"})
        self.assertNotIn("EVAL", self.text)
        self.assertNotIn("upload-artifact", self.text, "no artifact upload was added")
        self.assertEqual(list(self.job_map), ["gate", "post"])


class DefaultOffTests(unittest.TestCase):
    """What `main.py` receives for each state of the repository variable, through the real parser and gate."""

    def expression(self, flag: str) -> str:
        return env_lines(steps(jobs(read_workflow())["post"])[POST_STEP], flag)[0]

    def env_for(self, engine: str | None, live: str | None) -> dict[str, str]:
        return {"DESIGN_ENGINE": resolve(self.expression("DESIGN_ENGINE"), engine),
                "DESIGN_ENGINE_LIVE": resolve(self.expression("DESIGN_ENGINE_LIVE"), live)}

    def build(self, env: dict[str, str], dry_run: bool):
        with mock.patch.dict(os.environ, env, clear=True):
            return S.DesignStep.from_env(object(), dry_run=dry_run)

    def test_an_unset_variable_gives_false_which_the_parser_reads_as_off(self):
        env = self.env_for(None, None)
        self.assertEqual(env, {"DESIGN_ENGINE": "false", "DESIGN_ENGINE_LIVE": "false"})
        self.assertFalse(S.design_engine_requested(env))
        self.assertFalse(S.design_engine_live_requested(env))

    def test_with_both_variables_unset_neither_a_dry_nor_a_live_run_builds_a_design_step(self):
        env = self.env_for(None, None)
        for dry_run in (True, False):
            self.assertIsNone(self.build(env, dry_run), dry_run)

    def test_blank_false_and_odd_values_are_all_off(self):
        for value in ("", "false", "False", "0", "no", "off", "disabled", "enabled-ish", " "):
            env = self.env_for(value, value)
            for dry_run in (True, False):
                self.assertIsNone(self.build(env, dry_run), (value, dry_run))

    def test_the_second_switch_alone_does_nothing(self):
        env = self.env_for(None, "true")
        self.assertEqual(env["DESIGN_ENGINE"], "false")
        for dry_run in (True, False):
            self.assertIsNone(self.build(env, dry_run), dry_run)

    def test_the_first_switch_alone_allows_a_dry_run_but_a_live_run_ignores_it(self):
        env = self.env_for("true", None)
        self.assertIsNotNone(self.build(env, True))
        with self.assertLogs("autopost.design.design_step", "WARNING") as logs:
            self.assertIsNone(self.build(env, False))
        self.assertIn(S.DESIGN_IGNORED, "\n".join(logs.output))

    def test_both_variables_true_are_what_a_live_run_needs(self):
        self.assertIsNotNone(self.build(self.env_for("true", "true"), False))

    def test_the_resolver_matches_the_expression_shape(self):
        self.assertEqual(resolve("${{ vars.X || 'false' }}", None), "false")
        self.assertEqual(resolve("${{ vars.X || 'false' }}", ""), "false")
        self.assertEqual(resolve("${{ vars.X || 'false' }}", "true"), "true")
        with self.assertRaises(AssertionError):
            resolve("${{ secrets.X }}", None)


class SafeguardsStillPresentTests(unittest.TestCase):
    def setUp(self):
        self.text = read_workflow()
        self.step = steps(jobs(self.text)["post"])[POST_STEP]

    def test_approval_is_still_always_required_and_the_other_settings_are_unchanged(self):
        self.assertIn("# Approval is always required; REQUIRE_APPROVAL is ignored.", self.step)
        for line in ("REQUIRE_APPROVAL: ${{ vars.REQUIRE_APPROVAL || 'true' }}",
                     "APPROVAL_TIMEOUT_MIN: ${{ vars.APPROVAL_TIMEOUT_MIN || '60' }}",
                     "DRY_RUN: ${{ inputs.dry_run }}", "FORCE_SLOT: ${{ inputs.slot }}",
                     "SCHEDULED_SLOT: ${{ inputs.scheduled_slot }}", "exec python main.py"):
            self.assertIn(line, self.step)

    def test_the_dry_run_input_still_defaults_to_true_and_the_schedule_and_queue_are_unchanged(self):
        self.assertRegex(self.text, r"dry_run:\n +description: \"Draft only; do not publish or update history\"\n +type: boolean\n +default: true")
        self.assertEqual(re.findall(r'- cron: "([^"]+)"', self.text),
                         ["30 4 * * *", "30 8 * * *", "30 13 * * *", "10 5 * * *", "10 9 * * *", "10 14 * * *"])
        self.assertIn("group: autopost\n      cancel-in-progress: false", self.text)
        self.assertIn("timeout-minutes: 90", self.text)
        self.assertIn("python-version: \"3.12\"", self.text)

    def test_the_tests_still_run_before_the_post_and_the_alert_step_is_unchanged(self):
        labels = list(steps(jobs(self.text)["post"]))
        self.assertLess(labels.index("Run tests"), labels.index(POST_STEP))
        self.assertLess(labels.index(POST_STEP), labels.index("Save history, ledger and subscriber log"))
        self.assertEqual(labels[-1], "Tell the admin when the run failed or was cancelled")


if __name__ == "__main__":
    unittest.main()
