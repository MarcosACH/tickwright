"""Which file a write hook may act on, shared by the `PostToolUse` hooks.

Imported as a sibling module, like `_shell.py`. Stdlib only, because it runs before `uv sync`.
"""

import os
import subprocess


def _repo_root(cwd: str) -> str | None:
    """The repo `cwd` sits in, or None when it is not in one."""
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True
    )
    return result.stdout.strip() if result.returncode == 0 else None


def written_python_file(event: dict[str, object], cwd: str) -> tuple[str, str] | None:
    """The written file as `(repo root, repo-relative path)`, or None if out of scope.

    None means another tool, a file that is not Python, a path outside the repo, or a file
    that no longer exists.
    """
    if event.get("tool_name") not in ("Edit", "Write"):
        return None

    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    path = tool_input.get("file_path")
    if not isinstance(path, str) or not path.endswith(".py"):
        return None

    root = _repo_root(cwd)
    if root is None:
        return None

    absolute = os.path.normpath(os.path.join(cwd, os.path.expanduser(path)))
    if not absolute.startswith(root + os.sep) or not os.path.isfile(absolute):
        return None
    return root, os.path.relpath(absolute, root)
