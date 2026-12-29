"""``.agents/tools/file-issue.py``: one call files a complete issue.

The tests run the real command as a process. ``fake_gh.py`` stands in for ``gh`` on
``PATH``, because ``gh`` is the process boundary. Each test then looks at what the fake
GitHub holds, not at the order of the calls.
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import fake_gh
import pytest

_ROOT = Path(__file__).resolve().parent.parent
_TOOL = _ROOT / ".agents" / "tools" / "file-issue.py"


class GitHub:
    """The fake GitHub, and the command that runs against it."""

    def __init__(self, tmp_path: Path) -> None:
        self._state = tmp_path / "github.json"
        self._state.write_text(json.dumps({"issues": {}}))
        self._tool = _TOOL
        self._bin = tmp_path / "bin"
        self._bin.mkdir()
        gh = self._bin / "gh"
        gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_gh.__file__}" "$@"\n')
        gh.chmod(0o755)

    def file_issue(self, *args: str, body: str = "") -> subprocess.CompletedProcess[str]:
        # Only the fake is on PATH, so a missing fake can never fall through to the real gh.
        env = {"PATH": str(self._bin), "FAKE_GH_STATE": str(self._state)}
        return subprocess.run(
            [sys.executable, str(self._tool), *args],
            input=body,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    def already_has(self, number: int, *, database_id: int) -> None:
        state = json.loads(self._state.read_text())
        state["issues"][str(number)] = {"database_id": database_id}
        self._state.write_text(json.dumps(state))

    def breaks(self, calls: list[str]) -> None:
        """Make each named call fail the way ``gh`` fails on a server error."""
        state = json.loads(self._state.read_text())
        state["broken"] = calls
        self._state.write_text(json.dumps(state))

    def ignores(self, calls: list[str]) -> None:
        """Make each named call or create flag report success and change nothing."""
        state = json.loads(self._state.read_text())
        state["ignored"] = calls
        self._state.write_text(json.dumps(state))

    def hangs(self, calls: list[str]) -> None:
        """Make each named call reach GitHub and then never answer.

        The command runs from a copy with a short limit, so no test waits for the real one.
        """
        state = json.loads(self._state.read_text())
        state["hanging"] = calls
        self._state.write_text(json.dumps(state))
        source = _TOOL.read_text()
        limit = "GH_TIMEOUT_SECONDS = 30\n"
        assert limit in source
        self._tool = self._bin.parent / "file-issue.py"
        self._tool.write_text(source.replace(limit, "GH_TIMEOUT_SECONDS = 2\n"))

    @property
    def issues(self) -> dict[str, Any]:
        issues: dict[str, Any] = json.loads(self._state.read_text())["issues"]
        return issues


@pytest.fixture
def github(tmp_path: Path) -> GitHub:
    return GitHub(tmp_path)


def test_files_an_issue_on_the_board_as_todo_and_prints_its_url(
    github: GitHub, tmp_path: Path
) -> None:
    body = tmp_path / "body.md"
    body.write_text("## What to build\n\nA thing.\n")

    result = github.file_issue(
        "--title",
        "Build a thing",
        "--body-file",
        str(body),
        "--label",
        "infra",
        "--label",
        "engine",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "https://github.com/MarcosACH/tickwright/issues/900\n"
    assert github.issues["900"] == {
        "database_id": fake_gh.NEW_DATABASE_ID,
        "title": "Build a thing",
        "body": "## What to build\n\nA thing.\n",
        "labels": ["infra", "engine"],
        "assignees": ["@me"],
        "on_board": True,
        "status": "Todo",
    }


def test_files_a_deferred_issue_as_backlog(github: GitHub) -> None:
    result = github.file_issue(
        *("--title", "Later", "--body-file", "-", "--label", "polish", "--backlog"),
        body="Not yet.\n",
    )

    assert result.returncode == 0, result.stderr
    assert github.issues["900"]["status"] == "Backlog"
    assert github.issues["900"]["body"] == "Not yet.\n"


def test_takes_labels_joined_by_a_comma_as_gh_does(github: GitHub) -> None:
    result = github.file_issue("--title", "Bug", "--body-file", "-", "--label", "bug, engine")

    assert result.returncode == 0, result.stderr
    assert github.issues["900"]["labels"] == ["bug", "engine"]


def test_takes_a_label_in_any_case_as_gh_does(github: GitHub) -> None:
    result = github.file_issue("--title", "Bug", "--body-file", "-", "--label", "Bug")

    assert result.returncode == 0, result.stderr
    assert github.issues["900"]["labels"] == ["bug"]


def test_links_every_blocker_and_labels_the_issue_blocked(github: GitHub) -> None:
    github.already_has(774, database_id=7_000_000_774)
    github.already_has(775, database_id=7_000_000_775)

    result = github.file_issue(
        *("--title", "Second slice", "--body-file", "-", "--label", "tracer"),
        *("--blocked-by", "774", "--blocked-by", "775"),
    )

    assert result.returncode == 0, result.stderr
    assert github.issues["900"]["blocked_by"] == [774, 775]
    assert github.issues["900"]["labels"] == ["tracer", "blocked"]


def test_links_the_issue_under_its_parent(github: GitHub) -> None:
    github.already_has(700, database_id=7_000_000_700)

    result = github.file_issue(
        *("--title", "First slice", "--body-file", "-", "--label", "tracer"),
        *("--parent", "700"),
    )

    assert result.returncode == 0, result.stderr
    assert github.issues["700"]["sub_issues"] == [900]
    assert github.issues["900"]["labels"] == ["tracer"]


@pytest.mark.parametrize("flag", ["--parent", "--blocked-by"])
def test_creates_nothing_when_a_linked_issue_does_not_exist(github: GitHub, flag: str) -> None:
    github.already_has(774, database_id=7_000_000_774)

    result = github.file_issue(
        *("--title", "Slice", "--body-file", "-", "--label", "tracer"),
        *("--blocked-by", "774", flag, "999"),
    )

    assert result.returncode == 1
    assert list(github.issues) == ["774"]
    assert result.stdout == ""
    assert "#999" in result.stderr
    assert "Nothing was filed" in result.stderr
    assert "Traceback" not in result.stderr


_ON_BOARD = "on the project board with Status Todo"
_UNDER_PARENT = "sub-issue of #700"
_BLOCKED = "blocked by #774"


@pytest.mark.parametrize(
    ("broken", "missing"),
    [
        (["item-add"], [_ON_BOARD]),
        (["item-edit"], [_ON_BOARD]),
        (["sub_issues"], [_UNDER_PARENT]),
        (["blocked_by"], [_BLOCKED]),
        (["item-add", "sub_issues", "blocked_by"], [_ON_BOARD, _UNDER_PARENT, _BLOCKED]),
    ],
)
def test_a_failed_step_is_reported_and_the_other_steps_still_run(
    github: GitHub, broken: list[str], missing: list[str]
) -> None:
    github.already_has(700, database_id=7_000_000_700)
    github.already_has(774, database_id=7_000_000_774)
    github.breaks(broken)

    result = github.file_issue(
        *("--title", "Slice", "--body-file", "-", "--label", "tracer"),
        *("--parent", "700", "--blocked-by", "774"),
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert "#900" in result.stderr
    assert [x[4:] for x in result.stderr.splitlines() if x.startswith("  - ")] == missing
    done = {
        _ON_BOARD: github.issues["900"]["status"] == "Todo",
        _UNDER_PARENT: github.issues["700"].get("sub_issues") == [900],
        _BLOCKED: github.issues["900"].get("blocked_by") == [774],
    }
    assert [step for step, ok in done.items() if not ok] == missing


def test_an_issue_it_cannot_read_back_is_not_reported_as_filed_right(github: GitHub) -> None:
    github.breaks(["graphql"])

    result = github.file_issue("--title", "Slice", "--body-file", "-", "--label", "tracer")

    assert result.returncode == 1
    assert result.stdout == ""
    assert "#900" in result.stderr
    assert "could not be read back" in result.stderr
    assert "Traceback" not in result.stderr


def test_a_refused_create_is_reported_without_a_traceback(github: GitHub) -> None:
    github.breaks(["create"])

    result = github.file_issue("--title", "Slice", "--body-file", "-", "--label", "nope")

    assert result.returncode == 1
    assert result.stdout == ""
    assert github.issues == {}
    assert "gh could not create the issue" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize(
    ("ignored", "missing"),
    [
        ("--label", ["labelled tracer", "labelled blocked"]),
        ("--assignee", ["assigned"]),
        ("item-add", [_ON_BOARD]),
        ("item-edit", [_ON_BOARD]),
        ("sub_issues", [_UNDER_PARENT]),
        ("blocked_by", [_BLOCKED]),
    ],
)
def test_a_step_github_did_not_keep_is_reported(
    github: GitHub, ignored: str, missing: list[str]
) -> None:
    github.already_has(700, database_id=7_000_000_700)
    github.already_has(774, database_id=7_000_000_774)
    github.ignores([ignored])

    result = github.file_issue(
        *("--title", "Slice", "--body-file", "-", "--label", "tracer"),
        *("--parent", "700", "--blocked-by", "774"),
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert [x[4:] for x in result.stderr.splitlines() if x.startswith("  - ")] == missing


def test_the_url_is_printed_before_the_steps_that_can_fail(github: GitHub) -> None:
    github.breaks(["item-add"])

    result = github.file_issue("--title", "Slice", "--body-file", "-", "--label", "tracer")

    url = "https://github.com/MarcosACH/tickwright/issues/900"
    assert result.stderr.splitlines()[0] == f"file-issue: created {url}"
    assert "HTTP 502" in result.stderr


def test_a_step_that_never_answers_is_reported_and_the_other_steps_still_run(
    github: GitHub,
) -> None:
    github.already_has(700, database_id=7_000_000_700)
    github.hangs(["item-add"])

    result = github.file_issue(
        *("--title", "Slice", "--body-file", "-", "--label", "tracer", "--parent", "700")
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert "did not answer" in result.stderr
    assert [x[4:] for x in result.stderr.splitlines() if x.startswith("  - ")] == [_ON_BOARD]
    assert github.issues["700"]["sub_issues"] == [900]
    assert "Traceback" not in result.stderr


def test_a_create_that_never_answers_warns_that_the_issue_may_exist(github: GitHub) -> None:
    github.hangs(["create"])

    result = github.file_issue("--title", "Slice", "--body-file", "-", "--label", "tracer")

    assert result.returncode == 1
    assert result.stdout == ""
    assert "900" in github.issues
    assert "may exist" in result.stderr
    assert "Traceback" not in result.stderr


def test_a_linked_issue_that_never_answers_files_nothing(github: GitHub) -> None:
    github.already_has(700, database_id=7_000_000_700)
    github.hangs(["issues/700"])

    result = github.file_issue(
        *("--title", "Slice", "--body-file", "-", "--label", "tracer", "--parent", "700")
    )

    assert result.returncode == 1
    assert list(github.issues) == ["700"]
    assert "Nothing was filed" in result.stderr
    assert "Traceback" not in result.stderr


def test_a_read_back_that_never_answers_is_reported(github: GitHub) -> None:
    github.hangs(["number=900"])

    result = github.file_issue("--title", "Slice", "--body-file", "-", "--label", "tracer")

    assert result.returncode == 1
    assert result.stdout == ""
    assert "could not be read back" in result.stderr
    assert "Traceback" not in result.stderr
