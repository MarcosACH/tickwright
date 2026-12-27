#!/usr/bin/env python3
"""PostToolUse:Edit|Write: report long sentences in the Python file just written.

`CLAUDE.md` caps a sentence at 25 words. This hook reads comments and docstrings only.
It never blocks and never edits the file.
"""

import io
import json
import os
import re
import subprocess
import sys
import tokenize

# The cap in `CLAUDE.md`, under "How to write". A test holds the two together.
_LIMIT = 25

_SENTENCE_END = re.compile(r"[.?!][\"'`)*]*$")
_WORD = re.compile(r"\w")
_CITATION = re.compile(r"\([^()]*(ADR-|#)\d[^()]*\)")
_LIST_ITEM = re.compile(r"([-*]|\d+\.) ")
_NOT_PROSE = re.compile(r"[|+]|>>> ")

# One line of prose, with its line number in the file.
Line = tuple[int, str]


def _git(cwd: str, *args: str) -> str | None:
    """What git printed, or None when it failed."""
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else None


def _target(event: dict[str, object], cwd: str) -> tuple[str, str] | None:
    """The written file as `(repo root, repo-relative path)`, or None if out of scope."""
    tool_input = event.get("tool_input")
    if event.get("tool_name") not in ("Edit", "Write") or not isinstance(tool_input, dict):
        return None
    path = tool_input.get("file_path")
    if not isinstance(path, str) or not path.endswith(".py"):
        return None
    root = (_git(cwd, "rev-parse", "--show-toplevel") or "").strip()
    absolute = os.path.normpath(os.path.join(cwd, os.path.expanduser(path)))
    if not root or not absolute.startswith(root + os.sep) or not os.path.isfile(absolute):
        return None
    return root, os.path.relpath(absolute, root)


def _blocks(source: str) -> list[list[Line]]:
    """Each docstring, and each run of whole-line comments."""
    blocks: list[list[Line]] = []
    comments: list[Line] = []
    starts_statement = True
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        row = token.start[0]
        if token.type == tokenize.COMMENT:
            if token.line.strip().startswith("#"):
                if comments and comments[-1][0] != row - 1:
                    blocks.append(comments)
                    comments = []
                comments.append((row, token.string.lstrip("#")))
        elif token.type == tokenize.STRING and starts_statement:
            text = re.sub(r"^\w*(\"\"\"|'''|\"|')|(\"\"\"|'''|\"|')$", "", token.string)
            blocks.append([(row + i, line) for i, line in enumerate(text.splitlines())])
        if token.type not in (tokenize.COMMENT, tokenize.NL):
            starts_statement = token.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT)
    return [*blocks, comments]


def _paragraphs(block: list[Line]) -> list[list[Line]]:
    """The prose of a block. Each list item is its own paragraph, and samples are dropped."""
    paragraphs: list[list[Line]] = [[]]
    fenced = False
    sample_indent: int | None = None
    for row, line in block:
        text = line.strip()
        indent = len(line) - len(line.lstrip())
        if text.startswith("```"):
            fenced = not fenced
            text = ""
        if text and sample_indent is not None and indent <= sample_indent:
            sample_indent = None
        if not text or fenced or sample_indent is not None or _NOT_PROSE.match(text):
            paragraphs.append([])
            continue
        if _LIST_ITEM.match(text):
            paragraphs.append([])
        paragraphs[-1].append((row, text))
        if text.endswith("::"):
            sample_indent = indent
    return paragraphs


def _sentences(source: str) -> list[Line]:
    """Every sentence, with the line it starts on."""
    found: list[Line] = []
    for block in _blocks(source):
        for paragraph in _paragraphs(block):
            start, words = 0, list[str]()
            for row, line in paragraph:
                for word in line.split():
                    start = start if words else row
                    words.append(word)
                    if _SENTENCE_END.search(word):
                        found.append((start, " ".join(words)))
                        words = []
            if words:
                found.append((start, " ".join(words)))
    return found


def _length(sentence: str) -> int:
    """The word count. A bracketed ADR or issue citation is free, as it is in review."""
    return sum(1 for word in _CITATION.sub("", sentence).split() if _WORD.search(word))


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0
    cwd = event.get("cwd") or os.getcwd()
    target = _target(event, cwd)
    if target is None:
        return 0
    root, relative = target

    committed = _git(root, "show", f"HEAD:{relative}") or ""
    try:
        with open(os.path.join(root, relative), encoding="utf-8") as handle:
            sentences = _sentences(handle.read())
        old = {text for _, text in _sentences(committed)}
    except (OSError, ValueError, SyntaxError, tokenize.TokenError):
        return 0  # A half-written file is normal between two edits.
    findings = [
        f"{relative}:{row}: {_length(text)} words: {text[:80]}"
        for row, text in sentences
        if _length(text) > _LIMIT and text not in old
    ]
    if findings:
        report = f"New sentences over {_LIMIT} words. Split each one:\n" + "\n".join(findings)
        output = {"hookEventName": "PostToolUse", "additionalContext": report}
        print(json.dumps({"hookSpecificOutput": output}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
