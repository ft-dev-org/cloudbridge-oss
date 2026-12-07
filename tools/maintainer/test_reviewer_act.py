# SPDX-FileCopyrightText: 2026 CloudBridge contributors
# SPDX-License-Identifier: AGPL-3.0-only
"""python3 -I -m unittest discover -s tools/maintainer -p 'test_*.py'"""
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import reviewer_act as r  # noqa: E402

SHA = "a" * 40
REQ = ["DCO sign-off", "Analyze (python)"]
PR = {"state": "open", "draft": False, "base": {"ref": "main"}, "user": {"login": "contributor"}}
PASS = {name: "PASS" for name in r.REQUIRED_REVIEWS}
OK_RUNS = [{"id": 1, "name": n, "status": "completed", "conclusion": "success"} for n in REQ]


def decide(pr=PR, risk="low", verdicts=PASS, runs=OK_RUNS, statuses=(), required=REQ):
    return r.decide(pr, "cloudbridge-reviewer", {"risk": risk}, verdicts,
                    r.checks_passed(required, list(runs), list(statuses)), required)


class DecideTest(unittest.TestCase):
    def test_approves_only_when_everything_holds(self):
        self.assertEqual([], decide())

    def test_any_risk_but_low_is_refused(self):
        for risk in ("medium", "high", None, "LOW"):
            self.assertTrue(decide(risk=risk), risk)

    def test_both_reviews_must_pass(self):
        for name in r.REQUIRED_REVIEWS:
            for v in ("CONCERNS", "BLOCK", "UNAVAILABLE", None):
                verdicts = dict(PASS)
                if v is None:
                    del verdicts[name]
                else:
                    verdicts[name] = v
                self.assertTrue(decide(verdicts=verdicts), (name, v))
        self.assertTrue(decide(verdicts=dict(PASS, size="CONCERNS")))

    def test_no_self_approval_and_pr_state(self):
        self.assertTrue(decide(pr=dict(PR, user={"login": "Cloudbridge-Reviewer"})))
        self.assertTrue(decide(pr=dict(PR, user=None)))
        self.assertTrue(decide(pr=dict(PR, draft=True)))
        self.assertTrue(decide(pr=dict(PR, state="closed")))
        self.assertTrue(decide(pr=dict(PR, base={"ref": "develop"})))

    def test_required_checks(self):
        self.assertTrue(decide(runs=OK_RUNS[:1]))  # missing
        self.assertTrue(decide(required=[]))  # rules unreadable: fail closed
        failed_rerun = OK_RUNS + [{"id": 9, "name": REQ[0], "status": "completed", "conclusion": "failure"}]
        self.assertTrue(decide(runs=failed_rerun))  # the latest run counts
        pending = [dict(OK_RUNS[0]), {"id": 2, "name": REQ[1], "status": "in_progress", "conclusion": None}]
        self.assertTrue(decide(runs=pending))
        self.assertEqual([], decide(runs=OK_RUNS[:1], statuses=[{"context": REQ[1], "state": "success"}]))


class VerdictFileTest(unittest.TestCase):
    def test_only_the_exact_commit_and_well_formed_entries(self):
        good = {"sha": SHA, "results": [["technical (Claude Code)", {"verdict": "PASS"}]]}
        self.assertEqual({"technical (Claude Code)": "PASS"}, r.review_verdicts(good, SHA))
        self.assertEqual({}, r.review_verdicts(good, "b" * 40))
        for bad in (None, [], {"sha": SHA}, {"sha": SHA, "results": "x"}):
            self.assertEqual({}, r.review_verdicts(bad, SHA))
        odd = {"sha": SHA, "results": [["x"], "y", ["z", {"verdict": 1}], ["w", {"verdict": "PASS"}]]}
        self.assertEqual({"w": "PASS"}, r.review_verdicts(odd, SHA))

    def test_json_lines_keep_spaces(self):
        self.assertEqual([{"name": "Analyze (python)"}, {"a": 1}],
                         r.json_lines('{"name":"Analyze (python)"}\n\n{"a":1}\n'))


class TokenFileTest(unittest.TestCase):
    def test_permissions_enforced(self):
        with tempfile.TemporaryDirectory() as d:
            f = pathlib.Path(d) / "token"
            f.write_text("ghp_example\n")
            old = r.TOKEN_FILE
            r.TOKEN_FILE = f
            try:
                os.chmod(f, 0o644)
                with self.assertRaises(SystemExit):
                    r.read_token()
                os.chmod(f, 0o600)
                self.assertEqual("ghp_example", r.read_token())
                f.write_text("two words\n")
                with self.assertRaises(SystemExit):
                    r.read_token()
            finally:
                r.TOKEN_FILE = old


ROOT = pathlib.Path(__file__).resolve().parents[2]
TEAM = "@ft-dev-org/reviewers"


def _codeowners_regex(pattern: str) -> re.Pattern[str]:
    """GitHub CODEOWNERS pattern (gitignore rules) as a regular expression over a repository-relative path."""
    anchored = pattern.startswith("/") or "/" in pattern.rstrip("/")
    p, rx, i = pattern.lstrip("/"), "", 0
    while i < len(p):
        if p.startswith("**/", i):
            rx, i = rx + "(?:.*/)?", i + 3
        elif p.startswith("**", i):
            rx, i = rx + ".*", i + 2
        elif p[i] == "*":
            rx, i = rx + "[^/]*", i + 1
        elif p[i] == "?":
            rx, i = rx + "[^/]", i + 1
        else:
            rx, i = rx + re.escape(p[i]), i + 1
    return re.compile(("^" if anchored else "(?:^|/)") + rx + ("" if p.endswith("/") else "(?:/|$)"))


def owners(rules: list[tuple[re.Pattern[str], list[str]]], path: str) -> list[str]:
    found: list[str] = []
    for rx, who in rules:  # the last matching line wins
        if rx.search(path):
            found = who
    return found


def codeowners_rules() -> list[tuple[re.Pattern[str], list[str]]]:
    rules = []
    for line in (ROOT / ".github/CODEOWNERS").read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if parts and not parts[0].startswith("#"):
            rules.append((_codeowners_regex(parts[0]), parts[1:]))
    return rules


def repository_files() -> list[str]:
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files"], check=True, capture_output=True, text=True).stdout
        files = out.splitlines()
    except (OSError, subprocess.CalledProcessError):
        files = []
    if not files:  # not a Git checkout: walk the tree
        files = [str(p.relative_to(ROOT)) for p in ROOT.rglob("*")
                 if p.is_file() and not ({".git", "build", ".gradle"} & set(p.relative_to(ROOT).parts))]
    return files


class CodeownersDelegationTest(unittest.TestCase):
    def test_team_owns_only_low_risk_files(self):
        """Every file the reviewers team may approve must be low risk for the classifier (contribution-pipeline.md,
        section 3, condition 6). A failure means CODEOWNERS delegates too much: add an override line."""
        rules, sec = codeowners_rules(), r.classify_pr.codeowners_security_patterns(
            (ROOT / ".github/CODEOWNERS").read_text(encoding="utf-8"))
        delegated = [f for f in repository_files() if TEAM in owners(rules, f)]
        self.assertTrue(any(f == "README.md" for f in delegated))
        for f in delegated:
            self.assertEqual("low", r.classify_pr.classify([{"filename": f, "status": "modified"}], sec)["risk"], f)

    def test_sensitive_samples_are_not_delegated(self):
        rules = codeowners_rules()
        for f in ["android/CLAUDE.md", "AGENTS.md", "docs/scripts/run.sh", "docs/threat-model.md",
                  "docs/governance/dependency-policy.md", "hub/tests/conftest.py", "hub/tests/test_tls.py",
                  "hub/tests/test_private.py", "hub/tests/fixtures/x.txt", "android/core/network/src/test/x/T.kt",
                  "android/feature/private/src/test/x/T.kt", "android/app/src/main/x/A.kt", ".github/CODEOWNERS",
                  "fastlane/metadata/android/en-US/images/icon.png", "SECURITY.md"]:
            self.assertNotIn(TEAM, owners(rules, f), f)
        for f in ["README.md", "docs/install/android.md", "hub/tests/test_assets.py",
                  "android/feature/photos/src/test/x/T.kt", "fastlane/metadata/android/en-US/changelogs/12.txt"]:
            self.assertIn(TEAM, owners(rules, f), f)


if __name__ == "__main__":
    unittest.main()
