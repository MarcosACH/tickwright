"""A stand-in for the ``gh`` program that keeps a small GitHub in one JSON file.

``test_file_issue.py`` puts it on ``PATH`` as ``gh``. It knows only the calls that
``file-issue.py`` makes, and it refuses any other call with exit 2. Its answers copy what
``gh`` 2.93.0 printed for this repo. No test reaches GitHub.
"""

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

REPO = "MarcosACH/tickwright"
PROJECT_ID = "PVT_kwHOCO3Woc4BcODC"
STATUS_FIELD = "PVTSSF_lAHOCO3Woc4BcODCzhW4djE"
STATUS_NAMES = {"2ca48215": "Backlog", "5afbb6d2": "Todo"}
NEW_ISSUE = 900
NEW_DATABASE_ID = 7_000_000_900


def _flags(args: list[str]) -> dict[str, list[str]]:
    """Read ``--name value`` pairs. Every flag may repeat."""
    flags: dict[str, list[str]] = {}
    for name, value in zip(args[::2], args[1::2], strict=True):
        flags.setdefault(name, []).append(value)
    return flags


def _stored_labels(flags: dict[str, list[str]]) -> list[str]:
    """Match a label in any case and keep GitHub's spelling. Every label here is lower case."""
    return [name.lower() for name in flags.get("--label", [])]


def _refuse(message: str, code: int = 1) -> int:
    print(message, file=sys.stderr)
    return code


def _number_of(state: dict[str, Any], database_id: str) -> int | None:
    """Find an issue by database id. The link calls take that id, never the issue number."""
    for number, issue in state["issues"].items():
        if str(issue.get("database_id")) == database_id:
            return int(number)
    return None


def _read(state: dict[str, Any], number: str, query: str) -> dict[str, Any]:
    """Answer the read-back query with the fields it names, and no others."""
    issue = state["issues"][number]
    parents = [n for n, i in state["issues"].items() if int(number) in i.get("sub_issues", [])]
    status = {"name": issue["status"]} if issue["status"] else None
    item = {"project": {"id": PROJECT_ID}, "fieldValueByName": status}
    fields = {
        "labels": {"nodes": [{"name": name} for name in issue["labels"]]},
        "assignees": {"nodes": [{"login": "MarcosACH"} for _ in issue["assignees"]]},
        "parent": {"number": int(parents[0])} if parents else None,
        "blockedBy": {"nodes": [{"number": n} for n in issue.get("blocked_by", [])]},
        "projectItems": {"nodes": [item] if issue["on_board"] else []},
    }
    asked = {name: value for name, value in fields.items() if name in query}
    return {"data": {"repository": {"issue": asked}}}


def _answer(state: dict[str, Any], args: list[str]) -> int:
    if any(arg.endswith(call) for call in state.get("broken", []) for arg in args):
        return _refuse("gh: Bad Gateway (HTTP 502)")
    ignored = state.get("ignored", [])
    if args[:2] != ["issue", "create"] and any(a.endswith(c) for c in ignored for a in args):
        print(json.dumps({"id": f"PVTI_{NEW_ISSUE}", "type": "Issue"}))
        return 0
    match args:
        case ["api", "graphql", "-F", number_field, "-f", query]:
            print(json.dumps(_read(state, number_field.removeprefix("number="), query)))
            return 0
        case ["issue", "create", *rest]:
            flags = _flags(rest)
            if flags["-R"] != [REPO]:
                return _refuse("wrong repo", 2)
            body_file = flags["--body-file"][0]
            state["issues"][str(NEW_ISSUE)] = {
                "database_id": NEW_DATABASE_ID,
                "title": flags["--title"][0],
                "body": sys.stdin.read() if body_file == "-" else Path(body_file).read_text(),
                "labels": [] if "--label" in ignored else _stored_labels(flags),
                "assignees": [] if "--assignee" in ignored else flags.get("--assignee", []),
                "status": None,
                "on_board": False,
            }
            print(f"https://github.com/{REPO}/issues/{NEW_ISSUE}")
            return 0
        case ["project", "item-add", "2", *rest]:
            flags = _flags(rest)
            number = flags["--url"][0].rsplit("/", 1)[1]
            state["issues"][number]["on_board"] = True
            print(json.dumps({"id": f"PVTI_{number}", "type": "Issue"}))
            return 0
        case ["project", "item-edit", *rest]:
            flags = _flags(rest)
            if flags["--project-id"] != [PROJECT_ID] or flags["--field-id"] != [STATUS_FIELD]:
                return _refuse("wrong project or field", 2)
            number = flags["--id"][0].removeprefix("PVTI_")
            option = flags["--single-select-option-id"][0]
            state["issues"][number]["status"] = STATUS_NAMES[option]
            return 0
        case ["api", path, "--jq", ".id"] if path.startswith(f"repos/{REPO}/issues/"):
            issue = state["issues"].get(path.rsplit("/", 1)[1])
            if issue is None:
                # The real gh prints the error body on stdout too, and skips the --jq filter.
                print('{"message":"Not Found","status":"404"}', end="")
                return _refuse("gh: Not Found (HTTP 404)")
            print(issue["database_id"])
            return 0
        # Only `-F` matches. `-f` sends a string, and GitHub rejects a string id.
        case ["api", "-X", "POST", path, "-F", field] if path.endswith("/dependencies/blocked_by"):
            number = path.removeprefix(f"repos/{REPO}/issues/").split("/")[0]
            blocker = _number_of(state, field.removeprefix("issue_id="))
            if blocker is None:
                return _refuse("gh: Not Found (HTTP 404)")
            state["issues"][number].setdefault("blocked_by", []).append(blocker)
            return 0
        case ["api", "-X", "POST", path, "-F", field] if path.endswith("/sub_issues"):
            number = path.removeprefix(f"repos/{REPO}/issues/").split("/")[0]
            child = _number_of(state, field.removeprefix("sub_issue_id="))
            if child is None:
                return _refuse("gh: Not Found (HTTP 404)")
            state["issues"][number].setdefault("sub_issues", []).append(child)
            return 0
    return _refuse(f"fake gh does not know: {args}", 2)


def main() -> int:
    path = Path(os.environ["FAKE_GH_STATE"])
    state = json.loads(path.read_text())
    code = _answer(state, sys.argv[1:])
    path.write_text(json.dumps(state))
    # Hang after the write. GitHub can keep a change whose answer never arrives.
    if any(arg.endswith(call) for call in state.get("hanging", []) for arg in sys.argv[1:]):
        time.sleep(60)
    return code


if __name__ == "__main__":
    sys.exit(main())
