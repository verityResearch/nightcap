#!/usr/bin/env python3
"""SessionStart discovery and best-effort commit advisories; never execute input."""
from __future__ import annotations

import json
import re
import os
import shlex
import sys
from datetime import date
from pathlib import Path

from nightcap_memory import (REPO_ROOT, index_status, memory_directory,
                             record_layer_status, recovery_adoption_status,
                             preserved_copy_status)


def commit_directories(command: str, initial: Path) -> list[Path]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    segments = [[]]
    try:
        for token in lexer:
            if token and all(c in ";&|()" for c in token):
                segments.append([])
            else:
                segments[-1].append(token)
    except ValueError:
        return []

    def path(value, current):
        candidate = Path(os.path.expandvars(value)).expanduser()
        return (candidate if candidate.is_absolute() else current / candidate).resolve()

    cwd = initial
    targets = []
    for segment in segments:
        if segment and segment[0] == "cd":
            values = [s for s in segment[1:] if s != "--"]
            if values:
                cwd = path(values[0], cwd)
            continue
        for position, token in enumerate(segment):
            if Path(token).name != "git":
                continue
            current = cwd
            args = iter(segment[position + 1:])
            for arg in args:
                if arg in ("-C", "--work-tree"):
                    current = path(next(args, "."), current)
                elif arg.startswith("-C") and arg != "-C":
                    current = path(arg[2:], current)
                elif arg.startswith("--work-tree="):
                    current = path(arg.split("=", 1)[1], current)
                elif arg in ("-c", "--git-dir", "--namespace", "--config-env"):
                    next(args, None)
                elif arg.startswith("-"):
                    continue
                else:
                    if arg == "commit":
                        targets.append(current)
                    break
            break
    return targets


def relevant_commit(payload: dict) -> bool:
    if payload.get("tool_name") != "Bash":
        return False
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict) or not isinstance(tool_input.get("command"), str):
        return False
    cwd = Path(payload.get("cwd") or Path.cwd()).expanduser().resolve()
    directories = commit_directories(tool_input["command"], cwd)
    if not directories:
        return False
    roots = [REPO_ROOT.resolve(), memory_directory().parent]
    if any(directory.is_relative_to(root) for directory in directories for root in roots):
        return True
    claim_file = Path(os.environ.get("SAB_STATE_HOME") or Path.home() / ".claude/save-a-bud") / "cwds.json"
    try:
        claim = json.loads(claim_file.read_text()).get(payload.get("session_id"))
        return bool(claim and any(Path(claim).resolve().is_relative_to(root) for root in roots))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def short_term_due(root: Path, today: date | None = None) -> list[str]:
    """Weekly what's-live: short-term items unreviewed for 7+ days, or expired but still open."""
    today = today or date.today()
    due = []
    for f in sorted((Path(root) / "short-term").glob("st_*.md")):
        try:
            text = f.read_text(errors="ignore")
        except OSError:
            continue
        if re.search(r"status: *done", text):
            continue
        reviewed = re.search(r"reviewed: *(\d{4}-\d{2}-\d{2})", text)
        expires = re.search(r"expires: *(\d{4}-\d{2}-\d{2})", text)
        why = []
        if expires and date.fromisoformat(expires.group(1)) < today:
            why.append(f"expired {expires.group(1)}, still open")
        if not reviewed:
            why.append("never reviewed")
        elif (today - date.fromisoformat(reviewed.group(1))).days > 7:
            why.append(f"last reviewed {reviewed.group(1)}")
        if why:
            due.append(f"  {f.name} ({'; '.join(why)})")
    return due


def context(event: str, message: str) -> None:
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": message}}))


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        payload = {}
    mode = sys.argv[1] if len(sys.argv) > 1 else "session-start"
    if mode == "pre-tool-use" and not relevant_commit(payload):
        return 0
    status = index_status()
    lines = list(status["errors"])
    if status["unindexed"]:
        lines.append("Memories absent from MEMORY.md and its topic indexes:\n" +
                     "\n".join(f"  {name}" for name in status["unindexed"]))
    for item in status["oversize"]:
        verb = "is OVER" if item["over"] else "is near"
        lines.append(f"{item['name']} {verb} its load limit: {item['size'] / 1024:.1f} KB of "
                     f"{item['limit'] / 1024:.0f} KB ({item['fraction']:.0%}). A fresh session loads "
                     f"the index whole, so the tail is dropped SILENTLY. Split it before appending.")
    if status["missing_targets"]:
        lines.append("Index links with no file behind them:\n" +
                     "\n".join(f"  {m['index']} -> {m['target']} ({m['reason']})"
                                for m in status["missing_targets"]))
    if mode == "session-start":
        # Both of these catch failures that look exactly like success, so they have to be
        # INVOKED rather than merely available -- a check nothing calls has the same silent
        # failure mode as the convention it replaces. Errors only: when healthy they say
        # nothing, and the advisory already returns early if no lines accumulated.
        for check in (record_layer_status, recovery_adoption_status, preserved_copy_status):
            try:
                lines.extend(check(Path(status["root"]))["errors"])
            except Exception as exc:                      # never let an advisory break startup
                lines.append(f"{check.__name__} could not run: {exc}")
        due = short_term_due(Path(status["root"]))
        if due:
            lines.append("Short-term due for the weekly what's-live (walk with Tony, update, bump reviewed:):\n" + "\n".join(due))
    if mode == "session-start" and status["inbox"]:
        lines.append("INBOX.md is the curation review surface.")
    if not lines:
        return 0
    lines.append(f"Canonical memory: {status['root']}")
    if mode == "pre-tool-use":
        lines.append("Index advisory only: review and correct index drift. This hook does not stop the pending commit. Git separately enforces staged memory provenance.")
        context("PreToolUse", "\n".join(lines))
    else:
        context("SessionStart", "\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
