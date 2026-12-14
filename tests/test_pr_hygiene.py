"""Unit tests for scripts/check_pr_hygiene.py (pure logic, no GitHub calls)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from check_pr_hygiene import _violations  # noqa: E402


def pull(title: str, branch: str) -> dict[str, object]:
    return {"title": title, "head": {"ref": branch}}


def commits(*subjects: str) -> list[dict[str, object]]:
    return [{"commit": {"message": subject}} for subject in subjects]


def test_conventional_title_and_ticket_branch_pass() -> None:
    assert _violations(pull("feat: chat page", "ticket/17-chat-page"), commits("feat: x")) == []


def test_docs_lane_passes() -> None:
    assert _violations(pull("docs: plan", "docs/deployment-plan"), commits()) == []


def test_non_conventional_title_fails() -> None:
    problems = _violations(pull("update stuff", "ticket/17-chat-page"), commits())
    assert any("not Conventional Commits" in p and "update stuff" in p for p in problems)


def test_bad_branch_fails() -> None:
    problems = _violations(pull("feat: chat page", "feature/chat"), commits())
    assert any("not in an allowed lane" in p for p in problems)


def test_non_conventional_commit_subject_fails() -> None:
    problems = _violations(pull("feat: chat page", "ticket/17-chat-page"), commits("wip"))
    assert any("commit subject 'wip'" in p for p in problems)


def test_merge_subjects_are_exempt() -> None:
    problems = _violations(
        pull("feat: chat page", "ticket/17-chat-page"),
        commits("Merge branch 'main' into ticket/17-chat-page"),
    )
    assert problems == []


def test_scoped_and_bang_titles_pass() -> None:
    for title in ("fix(api): thread resume", "feat!: new pipeline", "chore(web): bump"):
        assert _violations(pull(title, "ticket/17-chat-page"), commits()) == []
