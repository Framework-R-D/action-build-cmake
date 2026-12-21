"""Exercise the guardrail's actual shell script without GitHub or Slack access."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import Any

WORKFLOW = Path(__file__).parents[1] / ".github/workflows/guardrail-audit-alert.yaml"
MERGED_AT = "2026-10-29T19:00:00Z"
PUSH_TIME = 1793300400
REPOSITORY = "example/action"


def workflow_script() -> str:
    """Extract the script so tests cannot drift from the workflow implementation."""
    pattern = r"^        run: \|\n((?:          .*\n|\n)+)"
    match = re.search(pattern, WORKFLOW.read_text(), re.M)
    if match is None:
        raise AssertionError("Could not find the guardrail workflow script")
    return textwrap.dedent(match.group(1))


def merged_pr(**overrides: Any) -> dict[str, Any]:
    """Build a matching PR record independently of the repository under test."""
    return {
        "merged_at": MERGED_AT,
        "merge_commit_sha": "sha",
        "base": {"ref": "main", "repo": {"full_name": REPOSITORY}},
    } | overrides


class GuardrailAlertTests(unittest.TestCase):
    """Check merge classification, failure handling, and payload safety."""

    def run_script(
        self, pages: str | None = None, **overrides: str
    ) -> tuple[subprocess.CompletedProcess[str], list[str] | None, str | None]:
        """Run with isolated API and delivery stubs, returning their captured calls."""
        with tempfile.TemporaryDirectory(prefix="guardrail-test-") as temp_dir:
            temp_path = Path(temp_dir)
            gh_args, curl_args = temp_path / "gh-args", temp_path / "curl-args"
            gh = temp_path / "gh"
            gh.write_text(
                '#!/bin/sh\nprintf "%s" "$*" > "$GH_ARGS"\n'
                'printf "%s" "$PR_PAGES"\nprintf "%s" "$GH_ERROR" >&2\nexit "$GH_EXIT"\n'
            )
            gh.chmod(0o755)
            curl = temp_path / "curl"
            curl.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys\n"
                'with open(os.environ["CURL_ARGS"], "x") as stream:\n'
                "    json.dump(sys.argv[1:], stream)\n"
                'if "--output" not in sys.argv or sys.argv[sys.argv.index("--output") + 1] != os.devnull:\n'
                '    print("private response body")\n'
                'if "--write-out" in sys.argv:\n'
                '    print(os.environ["HTTP_STATUS"])\n'
                'print(os.environ["SLACK_URL"], file=sys.stderr)\n'
                'sys.exit(int(os.environ["CURL_EXIT"]))\n'
            )
            curl.chmod(0o755)
            pr_pages = pages if pages is not None else json.dumps([[merged_pr()]])
            environment = (
                os.environ
                | {
                    "PATH": f"{temp_dir}:{os.environ['PATH']}",
                    "PR_PAGES": pr_pages,
                    "GH_ARGS": str(gh_args),
                    "CURL_ARGS": str(curl_args),
                    "GH_EXIT": "0",
                    "GH_ERROR": "",
                    "CURL_EXIT": "0",
                    "HTTP_STATUS": "200",
                    "GH_TOKEN": "test-token",
                    "SLACK_URL": "https://example.invalid",
                    "COMMIT_MSG": "test",
                    "PUSH_SHA": "sha",
                    "FORCED_PUSH": "false",
                    "PUSHED_AT": str(PUSH_TIME),
                    "REPO_NAME": REPOSITORY,
                    "ACTOR": "test",
                }
                | overrides
            )
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", workflow_script()],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )
            return (
                result,
                json.loads(curl_args.read_text()) if curl_args.exists() else None,
                gh_args.read_text() if gh_args.exists() else None,
            )

    def test_recent_merges_and_window_boundaries(self) -> None:
        """Normalize epoch/ISO event times and expose the bounded heuristic."""
        for pushed_at, alerts in [
            (str(PUSH_TIME), False),
            (MERGED_AT, False),
            (str(PUSH_TIME - 60), False),
            (str(PUSH_TIME + 60), False),
            (str(PUSH_TIME - 61), True),
            (str(PUSH_TIME + 61), True),
            (str(PUSH_TIME + 600), True),
            (str(PUSH_TIME + 86400), True),
        ]:
            with self.subTest(pushed_at=pushed_at):
                result, curl, gh = self.run_script(PUSHED_AT=pushed_at)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(curl is not None, alerts)
                self.assertEqual(
                    gh, f"api --paginate --slurp repos/{REPOSITORY}/commits/sha/pulls"
                )

    def test_queue_delays_and_reruns_do_not_change_event_time(self) -> None:
        """Runner timing must not replace the captured push timestamp."""
        for started in ["2026-10-29T19:16:00Z", "2026-10-30T19:00:00Z"]:
            with self.subTest(started=started):
                result, curl, _ = self.run_script(RUN_STARTED_AT=started)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNone(curl)

    def test_pr_identity_and_pagination(self) -> None:
        """Require a merged PR's resulting SHA and this repository's main branch."""
        other_branch = {"ref": "other", "repo": {"full_name": REPOSITORY}}
        other_repo = {"ref": "main", "repo": {"full_name": "other/action"}}
        for pages, alerts in [
            ([], True),
            ([[]], True),
            ([[merged_pr(merged_at=None)]], True),
            ([[merged_pr(merge_commit_sha="other")]], True),
            ([[merged_pr(base=other_branch)]], True),
            ([[merged_pr(base=other_repo)]], True),
            ([[], [merged_pr()]], False),
            ([[merged_pr(merged_at=None)], [merged_pr()]], False),
        ]:
            with self.subTest(pages=pages):
                result, curl, _ = self.run_script(json.dumps(pages))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(curl is not None, alerts)

    def test_forced_push_alerts_without_lookup(self) -> None:
        """A force push never earns a PR exemption, including bot pushes."""
        result, curl, gh = self.run_script(
            FORCED_PUSH="true", GH_EXIT="1", ACTOR="dependabot[bot]", PUSHED_AT=""
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNotNone(curl)
        self.assertIsNone(gh)
        self.assertIn("Forced push to main", result.stdout)

    def test_missing_or_invalid_event_time_alerts(self) -> None:
        """Unavailable correlation evidence must not suppress delivery."""
        for pushed_at in ["", "null", "invalid"]:
            with self.subTest(pushed_at=pushed_at):
                result, curl, gh = self.run_script(PUSHED_AT=pushed_at)
                self.assertEqual(result.returncode, 0)
                self.assertIsNotNone(curl)
                self.assertIsNone(gh)
                self.assertIn("The push timestamp is missing or invalid.", result.stdout)

    def test_verified_merges_do_not_require_webhook(self) -> None:
        """Only positive correlation exempts a push, independent of actor."""
        for actor in ["maintainer", "dependabot[bot]"]:
            with self.subTest(actor=actor):
                result, curl, gh = self.run_script(SLACK_URL="", ACTOR=actor)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("no alert needed", result.stdout)
                self.assertIsNone(curl)
                self.assertIsNotNone(gh)

    def test_required_alert_fails_without_webhook(self) -> None:
        """Forced, unmatched and unverifiable pushes have no bot exemption."""
        for overrides, notice in [
            ({"FORCED_PUSH": "true"}, "Forced push to main"),
            ({"PR_PAGES": "[[]]"}, "No matching PR merge for push to main"),
            ({"GH_EXIT": "1"}, "Could not verify PR merge for push to main"),
        ]:
            with self.subTest(overrides=overrides):
                result, curl, gh = self.run_script(
                    SLACK_URL="", ACTOR="dependabot[bot]", **overrides
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("required alert was not sent", result.stderr)
                self.assertIn(notice, result.stdout)
                self.assertIsNone(curl)
                self.assertEqual(gh is None, overrides.get("FORCED_PUSH") == "true")

    def test_missing_push_metadata_alerts_without_lookup(self) -> None:
        """A missing force flag or push identity must not earn an exemption."""
        for overrides in [{"FORCED_PUSH": ""}, {"PUSH_SHA": ""}, {"REPO_NAME": ""}]:
            with self.subTest(overrides=overrides):
                result, curl, gh = self.run_script(**overrides)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNotNone(curl)
                self.assertIsNone(gh)
                self.assertIn("Required push metadata is missing or invalid.", result.stdout)

    def test_lookup_errors_attempt_notification(self) -> None:
        """A failed or malformed lookup never gets reported as a proven direct push."""
        malformed = merged_pr(merged_at="invalid")
        invalid = [
            "",
            "invalid",
            "{}",
            "[{}]",
            "[[{}]]",
            "[] []",
            json.dumps([[malformed]]),
            json.dumps([[malformed], [merged_pr()]]),
            json.dumps([[merged_pr()], [malformed]]),
        ]
        for overrides, reason in [
            ({"GH_EXIT": "1"}, "The GitHub PR lookup failed."),
            *(
                ({"PR_PAGES": body}, "The GitHub PR lookup returned invalid data.")
                for body in invalid
            ),
        ]:
            with self.subTest(overrides=overrides):
                result, curl, gh = self.run_script(GH_ERROR="private API text", **overrides)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNotNone(gh)
                assert curl is not None
                notice = json.loads(curl[curl.index("--data") + 1])["text"]
                self.assertIn("Could not verify PR merge for push to main", notice)
                self.assertIn(reason, notice)
                self.assertNotIn("private API text", result.stdout + result.stderr)

    def test_slack_requires_http_200(self) -> None:
        """Reject redirects, unexpected successful statuses, and delivery failures."""
        for status, exit_code, error in [
            ("200", "0", None),
            ("204", "0", "HTTP 204"),
            ("301", "0", "HTTP 301"),
            ("302", "0", "HTTP 302"),
            ("307", "0", "HTTP 307"),
            ("308", "0", "HTTP 308"),
            ("400", "0", "HTTP 400"),
            ("000", "7", "curl exit 7"),
            ("200", "28", "curl exit 28"),
            ("private status text", "0", "HTTP unknown"),
        ]:
            with self.subTest(status=status, exit_code=exit_code):
                result, curl, _ = self.run_script(
                    "[[]]",
                    HTTP_STATUS=status,
                    CURL_EXIT=exit_code,
                )
                self.assertEqual(result.returncode == 0, error is None, result.stdout)
                if error is not None:
                    self.assertIn(error, result.stdout)
                for private in [
                    "https://example.invalid",
                    "private response body",
                    "private status text",
                ]:
                    self.assertNotIn(private, result.stdout + result.stderr)
                assert curl is not None
                self.assertEqual(curl[0], "--disable")
                self.assertEqual(curl[curl.index("--request") + 1], "POST")
                self.assertEqual(curl[curl.index("--connect-timeout") + 1], "10")
                self.assertEqual(curl[curl.index("--max-time") + 1], "30")
                self.assertEqual(curl[curl.index("--output") + 1], os.devnull)
                self.assertEqual(curl.count("https://example.invalid"), 1)
                self.assertNotIn("--retry", curl)

    def test_payload_escapes_untrusted_values(self) -> None:
        """Messages and actor names stay data rather than executable shell input."""
        message = 'quotes " and \\ backslashes\n$(exit 42) `exit 43`'
        result, curl, _ = self.run_script(
            "[[]]",
            COMMIT_MSG=message,
            ACTOR='actor"\\\n',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNotNone(curl)
        assert curl is not None
        payload = json.loads(curl[curl.index("--data") + 1])
        self.assertIn("No matching PR merge for push to main", payload["text"])
        self.assertIn(message, payload["text"])
        self.assertIn('actor"\\\n', payload["text"])
        self.assertNotIn("--location", curl)

    def test_workflow_uses_real_event_context(self) -> None:
        """Catch the unsupported-context defect that shell-only tests cannot see."""
        content = WORKFLOW.read_text()
        self.assertIn("PUSHED_AT: ${{ github.event.repository.pushed_at }}", content)
        self.assertNotIn("github.run_started_at", content)
        self.assertIn("\npermissions: {}\n", content)
        self.assertIn("pull-requests: read", content)


if __name__ == "__main__":
    unittest.main()
