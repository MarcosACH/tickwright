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
from collections.abc import Sequence
from contextlib import suppress
from functools import partial

REPO = "MarcosACH/tickwright"
OWNER = "MarcosACH"
PROJECT_NUMBER = "2"
PROJECT_ID = "PVT_kwHOCO3Woc4BcODC"
STATUS_FIELD = "PVTSSF_lAHOCO3Woc4BcODCzhW4djE"
STATUS_OPTIONS = {"Backlog": "2ca48215", "Todo": "5afbb6d2"}
# One call normally takes a few seconds. Without a limit, a stalled call hides a filed issue.
GH_TIMEOUT_SECONDS = 30
GH_FAILURES = (subprocess.CalledProcessError, subprocess.TimeoutExpired)

READ_BACK = """
query($number: Int!) { repository(owner: "MarcosACH", name: "tickwright") {
  issue(number: $number) {
    labels(first: 100) { nodes { name } }
    assignees(first: 10) { nodes { login } }
    parent { number }
    blockedBy(first: 100) { nodes { number } }
    projectItems(first: 10) { nodes {
      project { id }
      fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
    } }
  }
} }
"""


def _say(message: str) -> None:
    print(f"file-issue: {message}", file=sys.stderr)


def _gh(*args: str) -> str:
    try:
        result = subprocess.run(
            ["gh", *args],
            stdout=subprocess.PIPE,
            text=True,
            check=True,
            timeout=GH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        # gh prints its own errors, but a stopped gh prints nothing.
        call = " ".join(args[:2])
        _say(f"`gh {call}` did not answer in {GH_TIMEOUT_SECONDS} seconds.")
        raise
    return result.stdout.strip()


def _labels(args: argparse.Namespace) -> list[str]:
    # gh also reads `a,b` as two labels, so the read-back must look for two.
    names = [name.strip() for value in args.label for name in value.split(",")]
    # The pick order skips an issue by this label. It does not read the blocking link.
    return [*names, "blocked"] if args.blocked_by else names


def _create(args: argparse.Namespace) -> str:
    """Create the issue and return its URL."""
    labels = [part for name in _labels(args) for part in ("--label", name)]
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


def _database_id(number: int) -> str:
    """Look up the id that the link calls take.

    GitHub accepts an issue number there without an error, and then links an unrelated issue.
    """
    return _gh("api", f"repos/{REPO}/issues/{number}", "--jq", ".id")


def _link_blocker(number: int, blocker: int) -> None:
    _gh(
        *("api", "-X", "POST", f"repos/{REPO}/issues/{number}/dependencies/blocked_by"),
        *("-F", f"issue_id={_database_id(blocker)}"),
    )


def _link_parent(number: int, parent: int) -> None:
    _gh(
        *("api", "-X", "POST", f"repos/{REPO}/issues/{parent}/sub_issues"),
        *("-F", f"sub_issue_id={_database_id(number)}"),
    )


def _read_back(number: int) -> set[str]:
    """Name everything GitHub now holds for the issue, in lower case.

    Lower case because GitHub matches a label in any case and answers with its own spelling.
    """
    answer = _gh("api", "graphql", "-F", f"number={number}", "-f", f"query={READ_BACK}")
    issue = json.loads(answer)["data"]["repository"]["issue"]
    held = {f"labelled {label['name']}" for label in issue["labels"]["nodes"]}
    held |= {f"blocked by #{blocker['number']}" for blocker in issue["blockedBy"]["nodes"]}
    if issue["assignees"]["nodes"]:
        held.add("assigned")
    if issue["parent"]:
        held.add(f"sub-issue of #{issue['parent']['number']}")
    for item in issue["projectItems"]["nodes"]:
        if item["project"]["id"] == PROJECT_ID and item["fieldValueByName"]:
            held.add(f"on the project board with Status {item['fieldValueByName']['name']}")
    return {name.lower() for name in held}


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


def _fail(message: str, states: Sequence[str] = ()) -> int:
    _say("\n".join([message, *(f"  - {s}" for s in states)]))
    return 1


def main() -> int:
    args = _parse_args()
    # Check the links first. A wrong number found later would leave a half-filed issue.
    linked = [args.parent, *args.blocked_by] if args.parent is not None else args.blocked_by
    for other in linked:
        try:
            _database_id(other)
        except GH_FAILURES:
            return _fail(f"cannot read #{other}. Nothing was filed.")
    try:
        url = _create(args)
    except subprocess.CalledProcessError:
        return _fail("gh could not create the issue.")
    except subprocess.TimeoutExpired:
        return _fail("the issue may exist. Check GitHub before you run this again.")
    # Print it now. If this run is stopped during a later step, the issue can still be found.
    _say(f"created {url}")
    number = int(url.rsplit("/", 1)[1])
    status = "Backlog" if args.backlog else "Todo"
    # Each step is named by the state it leaves, in the same words that `_read_back` uses.
    steps = {f"on the project board with Status {status}": partial(_put_on_board, url, status)}
    if args.parent is not None:
        steps[f"sub-issue of #{args.parent}"] = partial(_link_parent, number, args.parent)
    for blocker in args.blocked_by:
        steps[f"blocked by #{blocker}"] = partial(_link_blocker, number, blocker)

    for step in steps.values():
        # Go on after a failure. The error is already printed, and the read-back finds the gap.
        with suppress(*GH_FAILURES):
            step()
    wanted = [*(f"labelled {name}" for name in _labels(args)), "assigned", *steps]
    try:
        held = _read_back(number)
    except GH_FAILURES:
        filed = f"filed #{number} ({url}), but it could not be read back."
        return _fail(f"{filed} Check by hand that it is:", wanted)
    missing = [name for name in wanted if name.lower() not in held]
    if missing:
        return _fail(f"filed #{number} ({url}), but it is not:", missing)
    print(url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
