#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 CloudBridge contributors
# SPDX-License-Identifier: AGPL-3.0-only
"""Deterministic risk class of a pull request, from its changed paths only (docs/governance/contribution-pipeline.md).

    classify_pr.py <files.json> [--codeowners .github/CODEOWNERS]

<files.json> is the GitHub "list pull request files" response (a JSON array of objects with "filename" and,
for renames, "previous_filename"). Prints one JSON object: {"risk": "low"|"medium"|"high", "reasons": [...],
"areas": [...]}. The reasons name OUR rules, never the contributor's file names, so the output is safe to post.

high   anything security-sensitive (every path in the CODEOWNERS "Security-sensitive" section), CI and repository
       configuration, governance and licensing, dependency manifests and lock files, database schemas and
       migrations, deployment. Always needs a human maintainer; never approved by automation.
medium any other source change. Automated assessment; a human maintainer approves.
low    documentation (outside governance), tests and synthetic test fixtures only. May be approved by the reviewer
       identity once every required check and both independent automated reviews pass.

Unknown or unparsable input is "high" (fail closed). Standard library only.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import sys
from pathlib import PurePosixPath

# Paths that always need a human maintainer, besides the CODEOWNERS security-sensitive section.
HIGH_RISK = [
    (".github/*", "CI and repository configuration"),
    ("tools/ci/*", "CI tooling"),
    ("tools/maintainer/*", "maintainer automation"),
    ("tools/oss-export/*", "export tooling"),
    ("deploy/*", "deployment"),
    ("*Dockerfile*", "container build"),
    ("*compose*.y*ml", "container deployment"),
    ("LICENSE*", "licensing"),
    ("LICENSES/*", "licensing"),
    ("REUSE.toml", "licensing"),
    ("NOTICE", "licensing"),
    ("THIRD_PARTY_NOTICES*", "licensing"),
    ("GOVERNANCE.md", "governance"),
    ("SECURITY.md", "governance"),
    ("CODE_OF_CONDUCT.md", "governance"),
    ("CONTRIBUTING.md", "governance"),
    ("docs/governance/*", "governance"),
    ("docs/threat-model.md", "security documentation"),
    ("*requirements*.txt", "dependencies"),
    ("*requirements*.in", "dependencies"),
    ("*pyproject.toml", "dependencies"),
    ("*libs.versions.toml", "dependencies"),
    ("*.gradle.kts", "build configuration and dependencies"),
    ("*gradle.properties", "build configuration"),
    ("*gradle/wrapper/*", "build toolchain"),
    ("*gradlew*", "build toolchain"),
    ("*Package.swift", "dependencies"),
    ("*Package.resolved", "dependencies"),
    ("*/schemas/*", "database schema"),
    ("*migrations*", "database migration"),
    ("*AndroidManifest.xml", "Android permissions and components"),
    ("*proguard*", "release shrinking rules"),
    ("android/app/src/main/assets/licenses/*", "licensing"),
]

LOW_RISK = [
    ("docs/*", "documentation"),
    ("*.md", "documentation"),
    ("*/src/test/*", "tests"),
    ("*/src/androidTest/*", "tests"),
    ("*/src/test*/*", "tests"),
    ("*/tests/*", "tests"),
    ("*/Tests/*", "tests"),
    ("fastlane/metadata/*", "store listing text"),
]

AREAS = [("hub/", "hub"), ("android/", "android"), ("bridge/", "macos"), ("docs/", "documentation"),
         (".github/", "ci"), ("tools/", "ci"), ("deploy/", "self-hosting")]


def codeowners_security_patterns(text: str) -> list[str]:
    """Patterns listed under the '# Security-sensitive' heading of CODEOWNERS (until the next heading)."""
    out, inside = [], False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            inside = line.lower().startswith("# security-sensitive")
            continue
        if inside and line:
            out.append(line.split()[0])
    return out


def _owner_match(pattern: str, path: str) -> bool:
    """CODEOWNERS-style match for the anchored patterns used in this repository."""
    p = pattern.lstrip("/")
    if p.endswith("/"):
        return path.startswith(p)
    return fnmatch.fnmatchcase(path, p)


def _glob(pattern: str, path: str) -> bool:
    return fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(PurePosixPath(path).name, pattern)


def classify(files: object, security_patterns: list[str]) -> dict:
    if not isinstance(files, list) or not files:
        return {"risk": "high", "reasons": ["no readable file list (fail closed)"], "areas": []}
    paths: list[str] = []
    for f in files:
        if not isinstance(f, dict) or not isinstance(f.get("filename"), str):
            return {"risk": "high", "reasons": ["unreadable file entry (fail closed)"], "areas": []}
        paths.append(f["filename"])
        if isinstance(f.get("previous_filename"), str):
            paths.append(f["previous_filename"])
    reasons: set[str] = set()
    risk = "low"
    for path in paths:
        if ".." in PurePosixPath(path).parts or path.startswith("/"):
            reasons.add("unexpected path form (fail closed)")
            risk = "high"
            continue
        if any(_owner_match(p, path) for p in security_patterns):
            reasons.add("security-sensitive code (CODEOWNERS)")
            risk = "high"
            continue
        hit = next((why for pat, why in HIGH_RISK if _glob(pat, path)), None)
        if hit:
            reasons.add(hit)
            risk = "high"
            continue
        low = next((why for pat, why in LOW_RISK if _glob(pat, path)), None)
        if low:
            reasons.add(low)
            continue
        reasons.add("source code")
        if risk == "low":
            risk = "medium"
    areas = sorted({name for prefix, name in AREAS for p in paths if p.startswith(prefix)})
    return {"risk": risk, "reasons": sorted(reasons), "areas": areas}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("files")
    ap.add_argument("--codeowners", default=".github/CODEOWNERS")
    a = ap.parse_args(argv)
    try:
        with open(a.files, encoding="utf-8") as fh:
            files = json.load(fh)
    except (OSError, ValueError):
        files = None
    try:
        with open(a.codeowners, encoding="utf-8") as fh:
            sec = codeowners_security_patterns(fh.read())
    except OSError:
        sec = []
    result = classify(files, sec)
    if not sec:
        result = {"risk": "high", "reasons": ["CODEOWNERS security section missing (fail closed)"],
                  "areas": result["areas"]}
    json.dump(result, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
