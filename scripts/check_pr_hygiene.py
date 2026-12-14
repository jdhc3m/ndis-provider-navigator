"""Check PR hygiene for the unattended conveyor: Conventional Commits and the branch lane.

Runs in CI on pull_request only. Fails the PR when the title or any commit subject
is not Conventional Commits, or when the branch is not `ticket/NN-slug` (the code
lane) or `docs/slug` (the docs lane). Merge subjects produced by branch updates
are exempt. Usage: `python scripts/check_pr_hygiene.py <PR number>` with
`GITHUB_TOKEN` and `GITHUB_REPOSITORY` in the environment.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request

TITLE_RE = re.compile(
    r"^(feat|fix|docs|chore|refactor|test|build|ci|perf|style|revert)"
    r"(\([a-z0-9./_-]+\))?!?: \S"
)
TICKET_BRANCH_RE = re.compile(r"^ticket/\d+-[a-z0-9-]+$")
DOCS_BRANCH_RE = re.compile(r"^docs/[a-z0-9-]+$")
MERGE_SUBJECT_RE = re.compile(r"^Merge ")
API_BASE = "https://api.github.com"


def _api_json(url: str, token: str) -> object:
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request) as response:
        return json.load(response)


def _text_field(payload: object, key: str) -> str:
    if isinstance(payload, dict):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    return ""


def _violations(pull: object, commits: object) -> list[str]:
    problems: list[str] = []
    title = _text_field(pull, "title")
    if not TITLE_RE.match(title):
        problems.append(
            f"PR title {title!r} is not Conventional Commits "
            "(type(scope)?: description, e.g. 'feat: ...')"
        )
    head = pull.get("head") if isinstance(pull, dict) else None
    branch = _text_field(head, "ref")
    if not (TICKET_BRANCH_RE.match(branch) or DOCS_BRANCH_RE.match(branch)):
        problems.append(
            f"branch {branch!r} is not in an allowed lane "
            "(ticket/NN-slug, or docs/slug for the docs lane)"
        )
    if not isinstance(commits, list):
        problems.append("could not read the PR's commits")
        return problems
    for entry in commits:
        commit = entry.get("commit") if isinstance(entry, dict) else None
        message = _text_field(commit, "message")
        subject = message.split("\n", 1)[0]
        if MERGE_SUBJECT_RE.match(subject):
            continue
        if not TITLE_RE.match(subject):
            problems.append(f"commit subject {subject!r} is not Conventional Commits")
    return problems


def main() -> int:
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    pr_number = sys.argv[1] if len(sys.argv) > 1 else ""
    missing = [
        name
        for name, value in (
            ("GITHUB_REPOSITORY", repo),
            ("GITHUB_TOKEN", token),
            ("PR number argument", pr_number),
        )
        if not value
    ]
    if missing:
        print(f"hygiene: cannot run without {', '.join(missing)}")
        return 2
    pull = _api_json(f"{API_BASE}/repos/{repo}/pulls/{pr_number}", token)
    commits = _api_json(f"{API_BASE}/repos/{repo}/pulls/{pr_number}/commits", token)
    problems = _violations(pull, commits)
    for problem in problems:
        print(f"hygiene: {problem}")
    if problems:
        return 1
    print("hygiene: title, commits and branch lane all conform")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
