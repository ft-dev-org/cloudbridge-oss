#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 CloudBridge contributors
# SPDX-License-Identifier: AGPL-3.0-only
"""Independent automated reviews of open pull requests (docs/governance/contribution-pipeline.md).

Runs on a maintainer's machine (for this project: the DGX build host) from a timer, using the maintainer's existing
Claude Code and Codex CLI logins. No API keys, no repository write access by default.

    ai_review.py [--mode report|act] [--pr N]

report (default)  Reviews every open, non-draft pull request whose head commit has not been reviewed yet, and writes
                  the results and a daily digest under $CB_REVIEW_STATE (default ~/.local/state/cloudbridge-review).
                  Posts nothing.
act               Same, then acts through the dedicated REVIEWER identity only ($CB_REVIEWER_TOKEN_FILE, a
                  fine-grained token for that account, never a maintainer's own token):
                  - risk: low, every required check green, both reviews PASS, head unchanged -> APPROVE + auto-merge;
                  - otherwise -> one COMMENT review with the findings (never "request changes", never approve).
                  Without both reviewers available it never approves.

The diff is UNTRUSTED input. The models get it on stdin with no tools; they only return a verdict. The decision to
approve is made here, by deterministic rules (risk label from the base-branch classifier, check states, head SHA),
and an automated approval can only satisfy review on paths the reviewer account code-owns (.github/CODEOWNERS).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

REPO = os.environ.get("CB_REPO", "ft-dev-org/cloudbridge-oss")
STATE = pathlib.Path(os.environ.get("CB_REVIEW_STATE", "~/.local/state/cloudbridge-review")).expanduser()
TOKEN_FILE = os.environ.get("CB_REVIEWER_TOKEN_FILE", "")
PROMPTS = pathlib.Path(__file__).resolve().parent / "prompts"
MAX_DIFF = 300_000
TIMEOUT = 900
VERDICTS = ("PASS", "CONCERNS", "BLOCK")


def gh(*args: str, token: str | None = None, stdin: str | None = None) -> str:
    env = dict(os.environ)
    if token:
        env["GH_TOKEN"] = token
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, env=env, input=stdin).stdout


def ghj(*args: str):
    return json.loads(gh(*args) or "null")


def run_model(cmd: list[str], prompt: str, diff: str) -> dict:
    """Runs one reviewer with no repository, no credentials of ours and no tools. Returns the parsed verdict."""
    with tempfile.TemporaryDirectory(prefix="cb-review-") as tmp:
        try:
            out = subprocess.run(cmd, input=prompt + "\n\n<diff>\n" + diff + "\n</diff>\n", capture_output=True,
                                 text=True, timeout=TIMEOUT, cwd=tmp).stdout
        except (OSError, subprocess.TimeoutExpired) as e:
            return {"verdict": "UNAVAILABLE", "summary": f"reviewer did not run ({type(e).__name__})", "findings": []}
    m = re.search(r"\{.*\}", out, re.S)
    try:
        v = json.loads(m.group(0)) if m else {}
    except ValueError:
        v = {}
    if v.get("verdict") not in VERDICTS:
        return {"verdict": "UNAVAILABLE", "summary": "no valid verdict returned", "findings": []}
    v["findings"] = [str(f)[:500] for f in v.get("findings", [])][:15]
    v["summary"] = str(v.get("summary", ""))[:1500]
    return v


def reviewers() -> list[tuple[str, list[str], str]]:
    out = []
    if shutil.which("claude"):
        out.append(("technical (Claude Code)", ["claude", "-p", "--max-turns", "1", "--output-format", "text",
                                                 "--disallowedTools", "Bash,Edit,Write,Read,Glob,Grep,WebFetch,"
                                                 "WebSearch,NotebookEdit,Task"], "technical.md"))
    if shutil.which("codex"):
        out.append(("security and regression (Codex)", ["codex", "exec", "--sandbox", "read-only",
                                                         "--skip-git-repo-check", "-"], "security.md"))
    return out


def required_checks_green(sha: str) -> bool:
    rules = ghj("api", f"repos/{REPO}/rules/branches/main")
    needed = {c["context"] for r in rules if r.get("type") == "required_status_checks"
              for c in r["parameters"]["required_status_checks"]}
    runs = ghj("api", "--paginate", f"repos/{REPO}/commits/{sha}/check-runs", "--jq", "[.check_runs[]]")
    ok = {r["name"] for r in (runs or []) if r.get("conclusion") == "success"}
    return bool(needed) and needed <= ok


def review_pr(pr: dict, mode: str, token: str | None, digest: list[str]) -> None:
    n, sha = pr["number"], pr["headRefOid"]
    done = STATE / "reviewed" / f"{n}-{sha}.json"
    if done.exists():
        return
    labels = {l["name"] for l in pr.get("labels", [])}
    risk = next((l.split(": ", 1)[1] for l in labels if l.startswith("risk: ")), "unassessed")
    diff = gh("pr", "diff", str(n), "-R", REPO)
    results = []
    if len(diff) > MAX_DIFF:
        results.append(("size", {"verdict": "CONCERNS", "summary": "Too large for automated review; a maintainer "
                                 "reviews it (consider splitting it).", "findings": []}))
    else:
        for name, cmd, prompt in reviewers():
            results.append((name, run_model(cmd, (PROMPTS / prompt).read_text(encoding="utf-8"), diff)))
    both = len(results) >= 2 and all(v["verdict"] == "PASS" for _, v in results)
    head_now = ghj("pr", "view", str(n), "-R", REPO, "--json", "headRefOid")["headRefOid"]
    approve = (mode == "act" and token and both and risk == "low" and head_now == sha and not pr.get("isDraft")
               and required_checks_green(sha))
    body = [f"Automated review of {sha[:7]} (risk: {risk}). Advisory; it never replaces the required checks.", ""]
    for name, v in results:
        body.append(f"**{name}: {v['verdict']}**. {v['summary']}")
        body += [f"- {f}" for f in v["findings"]]
        body.append("")
    if not approve and risk != "low":
        body.append("A maintainer will review this pull request.")
    text = "\n".join(body)
    action = "report only"
    if mode == "act" and token and head_now == sha:
        event = "APPROVE" if approve else "COMMENT"
        gh("api", "-X", "POST", f"repos/{REPO}/pulls/{n}/reviews", "--input", "-", token=token,
           stdin=json.dumps({"commit_id": sha, "event": event, "body": text}))
        action = "approved (auto-merge enabled)" if approve else "commented"
        if approve:
            gh("pr", "merge", str(n), "-R", REPO, "--auto", "--squash", token=token)
    done.parent.mkdir(parents=True, exist_ok=True)
    done.write_text(json.dumps({"pr": n, "sha": sha, "risk": risk, "results": results, "action": action}, indent=1))
    verdicts = ", ".join(f"{name.split(' (')[0]} {v['verdict']}" for name, v in results) or "no reviewer available"
    if any(v["verdict"] == "BLOCK" for _, v in results) or risk == "high":
        who = "**maintainer** (founder only for security, licensing, governance, architecture)"
    elif approve:
        who = "-"
    else:
        who = "maintainer"
    digest.append(f"| #{n} | {risk} | {verdicts} | {action} | {who} |")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["report", "act"], default="report")
    ap.add_argument("--pr", type=int)
    a = ap.parse_args(argv)
    token = None
    if a.mode == "act":
        p = pathlib.Path(TOKEN_FILE).expanduser() if TOKEN_FILE else None
        if not p or not p.is_file() or (p.stat().st_mode & 0o077):
            print("act mode needs CB_REVIEWER_TOKEN_FILE (mode 0600); running in report mode", file=sys.stderr)
            a.mode = "report"
        else:
            token = p.read_text(encoding="utf-8").strip()
    prs = ghj("pr", "list", "-R", REPO, "--state", "open", "-L", "100",
              "--json", "number,headRefOid,labels,isDraft,author")
    digest: list[str] = []
    for pr in prs:
        if pr.get("isDraft") or (a.pr and pr["number"] != a.pr):
            continue
        if pr.get("author", {}).get("login") in ("app/dependabot", "dependabot"):
            continue  # dependency-policy.md: Dependabot has its own fail-closed workflow
        try:
            review_pr(pr, a.mode, token, digest)
        except subprocess.CalledProcessError as e:
            digest.append(f"| #{pr['number']} | ? | error ({e.returncode}) | none | maintainer |")
    if digest:
        day = dt.date.today().isoformat()
        f = STATE / f"digest-{day}.md"
        new = not f.exists()
        with f.open("a", encoding="utf-8") as fh:
            if new:
                fh.write(f"# CloudBridge contributions {day}\n\n| PR | Risk | Reviews | Action | Escalate to |\n"
                         "|---|---|---|---|---|\n")
            fh.write("\n".join(digest) + "\n")
        print(f.read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
