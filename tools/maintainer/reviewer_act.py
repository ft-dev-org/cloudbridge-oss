#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 CloudBridge contributors
# SPDX-License-Identifier: AGPL-3.0-only
"""Approval by the dedicated reviewer identity, for LOW-RISK pull requests only
(docs/governance/contribution-pipeline.md, section 3).

    reviewer_act.py [--act] [--pr N]

Dry run unless --act is given: it prints what it would do and posts nothing.

Runs as its own operating-system user, the only one that can read the reviewer identity's token (file named by
$CB_REVIEWER_TOKEN_FILE, mode 0600). The model reviews (ai_review.py) run as a different user and never see the token;
this script reads their result files ($CB_REVIEW_RESULTS) as untrusted input and uses nothing from them but the
verdict enums of the exact head commit. It never runs a model, never posts model text and never merges directly.

A pull request is approved only if ALL of these hold, re-checked immediately before approving:
- it is open, not a draft, targets main, and its author is not the reviewer identity;
- the risk is "low", recomputed now with main's classifier and CODEOWNERS on the API file list of that head;
- the technical (Claude Code) and the security and regression (Codex) reviews of that exact head both say PASS;
- every required status check of main (read from the repository rules) succeeded on that exact head;
- the head commit did not move.
Then it posts an APPROVE review bound to that commit (fixed text) and enables auto-merge pinned to the same commit.
Any new push dismisses the approval (ruleset: dismiss stale reviews) and the process starts again.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import classify_pr  # noqa: E402

REPO = os.environ.get("CB_REPO", "ft-dev-org/cloudbridge-oss")
RESULTS = pathlib.Path(os.environ.get("CB_REVIEW_RESULTS", "~/.local/state/cloudbridge-review/reviewed")).expanduser()
STATE = pathlib.Path(os.environ.get("CB_REVIEWER_STATE", "~/.local/state/cloudbridge-reviewer")).expanduser()
TOKEN_FILE = pathlib.Path(os.environ.get("CB_REVIEWER_TOKEN_FILE", "~/.config/cloudbridge-reviewer/token")).expanduser()
REQUIRED_REVIEWS = ("technical (Claude Code)", "security and regression (Codex)")
APPROVAL_BODY = ("Automated low-risk review: documentation, tests or store text only; both independent automated "
                 "reviews passed on this exact commit and every required check succeeded. Any new push dismisses "
                 "this approval. See docs/governance/contribution-pipeline.md.")


def read_token() -> str:
    """The token file must be a regular file owned by this user and unreadable by anyone else."""
    st = TOKEN_FILE.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise SystemExit(f"refusing {TOKEN_FILE}: must be a regular file owned by this user with mode 0600")
    token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not token or any(c.isspace() for c in token):
        raise SystemExit(f"refusing {TOKEN_FILE}: unexpected content")
    return token


class GH:
    def __init__(self, token: str):
        # Only what gh needs: no other environment variables reach it.
        self.env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL")}
        self.env["GH_TOKEN"] = token

    def __call__(self, *args: str) -> str:
        return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, timeout=120,
                              env=self.env).stdout

    def api(self, path: str, paginate: bool = False, jq: str | None = None):
        args = ["api", path] + (["--paginate"] if paginate else []) + (["--jq", jq] if jq else [])
        out = self(*args)
        return out if jq else json.loads(out)


# ---- decision (pure, unit tested) ------------------------------------------------------------------------------------
def review_verdicts(result: object, sha: str) -> dict[str, str]:
    """Verdicts of a result file for exactly this head commit; anything malformed yields nothing."""
    if not isinstance(result, dict) or result.get("sha") != sha or not isinstance(result.get("results"), list):
        return {}
    out: dict[str, str] = {}
    for item in result["results"]:
        if (isinstance(item, list) and len(item) == 2 and isinstance(item[0], str) and isinstance(item[1], dict)
                and isinstance(item[1].get("verdict"), str)):
            out[item[0]] = item[1]["verdict"]
    return out


def checks_passed(required: list[str], check_runs: list[dict], statuses: list[dict]) -> list[str]:
    """Names of required checks that did NOT succeed (latest run per name; a commit status also counts)."""
    latest: dict[str, dict] = {}
    for run in check_runs:
        name = run.get("name")
        if isinstance(name, str) and (name not in latest or run.get("id", 0) > latest[name].get("id", 0)):
            latest[name] = run
    ok_status = {s.get("context") for s in statuses if s.get("state") == "success"}
    missing = []
    for name in required:
        run = latest.get(name)
        if not ((run and run.get("status") == "completed" and run.get("conclusion") == "success") or name in ok_status):
            missing.append(name)
    return missing


def decide(pr: dict, reviewer: str, risk: dict, verdicts: dict[str, str], failed_checks: list[str],
           required: list[str]) -> list[str]:
    """Reasons NOT to approve; an empty list means approve."""
    why = []
    if pr.get("state") != "open":
        why.append("not open")
    if pr.get("draft"):
        why.append("draft")
    if (pr.get("base") or {}).get("ref") != "main":
        why.append("base is not main")
    author = (pr.get("user") or {}).get("login")
    if not author or author.lower() == reviewer.lower():
        why.append("authored by the reviewer identity")
    if risk.get("risk") != "low":
        why.append(f"risk is {risk.get('risk')!s}")
    for name in REQUIRED_REVIEWS:
        if verdicts.get(name) != "PASS":
            why.append(f"{name}: {verdicts.get(name, 'missing')}")
    if "size" in verdicts:
        why.append("too large for automated review")
    if not required:
        why.append("no required checks could be read (fail closed)")
    if failed_checks:
        why.append(f"{len(failed_checks)} required check(s) not successful")
    return why


# ---- orchestration --------------------------------------------------------------------------------------------------
def json_lines(text: str) -> list:
    """One compact JSON value per line (gh --jq '... | tojson'); values may contain spaces, never raw newlines."""
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def assess(gh: GH, n: int, reviewer: str, required: list[str]) -> tuple[dict, list[str]]:
    pr = gh.api(f"repos/{REPO}/pulls/{n}")
    sha = pr["head"]["sha"]
    files = json_lines(gh.api(f"repos/{REPO}/pulls/{n}/files?per_page=100", paginate=True, jq=".[] | tojson"))
    codeowners = (HERE.parent.parent / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    sec = classify_pr.codeowners_security_patterns(codeowners)
    risk = classify_pr.classify(files, sec, pr.get("changed_files")) if sec else {"risk": "high"}
    try:
        result = json.loads((RESULTS / f"{n}-{sha}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result = None
    runs = json_lines(gh.api(f"repos/{REPO}/commits/{sha}/check-runs?per_page=100", paginate=True,
                             jq=".check_runs[] | tojson"))
    statuses = gh.api(f"repos/{REPO}/commits/{sha}/status").get("statuses", [])
    why = decide(pr, reviewer, risk, review_verdicts(result, sha), checks_passed(required, runs, statuses), required)
    return pr, why


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--act", action="store_true", help="post approvals (default: dry run)")
    ap.add_argument("--pr", type=int)
    a = ap.parse_args(argv)
    gh = GH(read_token())
    reviewer = gh.api("user", jq=".login").strip()
    rules = gh.api(f"repos/{REPO}/rules/branches/main")
    required = sorted({c["context"] for r in rules if r.get("type") == "required_status_checks"
                       for c in r.get("parameters", {}).get("required_status_checks", [])})
    numbers = [a.pr] if a.pr else [int(x) for x in gh.api(f"repos/{REPO}/pulls?state=open&base=main&per_page=100",
                                                            paginate=True, jq=".[].number").split()]
    STATE.mkdir(parents=True, exist_ok=True)
    for n in numbers:
        try:
            pr, why = assess(gh, n, reviewer, required)
            sha = pr["head"]["sha"]
            done = STATE / f"{n}-{sha}.approved"
            if why:
                print(f"#{n} {sha[:7]}: not approved ({'; '.join(why)})")
                continue
            if done.exists():
                continue
            if gh.api(f"repos/{REPO}/pulls/{n}", jq=".head.sha").strip() != sha:
                print(f"#{n}: head moved; skipped until the next run")
                continue
            if not a.act:
                print(f"#{n} {sha[:7]}: WOULD approve and enable auto-merge (dry run)")
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
                json.dump({"commit_id": sha, "event": "APPROVE", "body": APPROVAL_BODY}, fh)
            try:
                gh("api", "-X", "POST", f"repos/{REPO}/pulls/{n}/reviews", "--input", fh.name)
            finally:
                os.unlink(fh.name)
            gh("pr", "merge", str(n), "-R", REPO, "--auto", "--squash", "--match-head-commit", sha)
            done.write_text("approved\n", encoding="utf-8")
            print(f"#{n} {sha[:7]}: approved; auto-merge enabled for this commit")
        except Exception as e:  # one pull request must not stop the others; never print the token or raw output
            print(f"#{n}: error ({type(e).__name__}); not approved")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
