#!/usr/bin/env python3
"""File a complete GitHub issue in one call.

``gh issue create`` leaves the issue off the project board, and an issue off the board is
invisible to triage. This command does the whole job. The rules for a complete issue are in
``docs/agents/issue-tracker.md``.
"""

import argparse
import json
import subprocess
import sys

REPO = "MarcosACH/tickwright"
OWNER = "MarcosACH"
PROJECT_NUMBER = "2"
PROJECT_ID = "PVT_kwHOCO3Woc4BcODC"
STATUS_FIELD = "PVTSSF_lAHOCO3Woc4BcODCzhW4djE"
STATUS_OPTIONS = {"Backlog": "2ca48215", "Todo": "5afbb6d2"}


def _gh(*args: str) -> str:
    result = subprocess.run(["gh", *args], stdout=subprocess.PIPE, text=True, check=True)
    return result.stdout.strip()


def _create(args: argparse.Namespace) -> str:
    """Create the issue and return its URL."""
    # The pick order skips an issue by this label. It does not read the blocking link.
    names = [*args.label, "blocked"] if args.blocked_by else args.label
    labels = [part for name in names for part in ("--label", name)]
    return _gh(
        *("issue", "create", "-R", REPO),
        *("--title", args.title),
        *("--body-file", args.body_file),
        *("--assignee", "@me"),
        *labels,
    )


def _put_on_board(url: str, status: str) -> None:
    item = _gh(
        *("project", "item-add", PROJECT_NUMBER),
        *("--owner", OWNER),
        *("--url", url),
        *("--format", "json"),
    )
    _gh(
        *("project", "item-edit"),
        *("--project-id", PROJECT_ID),
        *("--id", json.loads(item)["id"]),
        *("--field-id", STATUS_FIELD),
        *("--single-select-option-id", STATUS_OPTIONS[status]),
    )


def _link_blocker(url: str, blocker: int) -> None:
    number = url.rsplit("/", 1)[1]
    # The link takes the database id. GitHub accepts an issue number here without an error,
    # and then links an unrelated issue.
    database_id = _gh("api", f"repos/{REPO}/issues/{blocker}", "--jq", ".id")
    _gh(
        *("api", "-X", "POST", f"repos/{REPO}/issues/{number}/dependencies/blocked_by"),
        *("-F", f"issue_id={database_id}"),
    )


def _link_parent(url: str, parent: int) -> None:
    number = url.rsplit("/", 1)[1]
    database_id = _gh("api", f"repos/{REPO}/issues/{number}", "--jq", ".id")
    _gh(
        *("api", "-X", "POST", f"repos/{REPO}/issues/{parent}/sub_issues"),
        *("-F", f"sub_issue_id={database_id}"),
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="File a complete GitHub issue in one call.")
    parser.add_argument("--title", required=True)
    parser.add_argument("--body-file", required=True, help="a path, or - to read stdin")
    parser.add_argument("--label", action="append", required=True, help="repeat for more labels")
    parser.add_argument("--parent", type=int, metavar="NUMBER", help="file it as a sub-issue")
    parser.add_argument(
        "--blocked-by",
        action="append",
        type=int,
        default=[],
        metavar="NUMBER",
        help="an issue that must close first, repeat for more",
    )
    parser.add_argument("--backlog", action="store_true", help="set Status Backlog, not Todo")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    url = _create(args)
    _put_on_board(url, "Backlog" if args.backlog else "Todo")
    if args.parent is not None:
        _link_parent(url, args.parent)
    for blocker in args.blocked_by:
        _link_blocker(url, blocker)
    print(url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
