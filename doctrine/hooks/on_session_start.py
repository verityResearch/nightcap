#!/usr/bin/env python3
"""Refresh doctrine context at every supported SessionStart boundary.

welcome.md is the compressed base doctrine. Its `{instance}` placeholder becomes the callsign the
home repository declares in `.doxastele/callsign`, `.doxastele/doxastele.json`, or
`.mnemescape/mnemescape.json` (in that order, for compatibility), or the role-name "agent" when
there is none — the doctrine's own unentitled state, never an invented name.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

CALLSIGN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


def instance_name() -> str:
    start = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    try:
        r = subprocess.run(["git", "-C", start, "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=5)
        top = r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        top = ""
    base = Path(top or start)
    # Plain callsign file first, then the JSON forms kept for compatibility.
    for candidate in (
        base / ".doxastele" / "callsign",
        base / ".doxastele" / "doxastele.json",
        base / ".mnemescape" / "mnemescape.json",
    ):
        try:
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8")
                if candidate.name == "callsign":  # plain text: the name alone
                    callsign = text.strip()
                    if CALLSIGN_RE.match(callsign):
                        return callsign
                    continue
                data = json.loads(text)
                if isinstance(data, dict):
                    callsign = data.get("callsign")
                    nested = data.get("claude")
                    if not callsign and isinstance(nested, dict):
                        callsign = nested.get("callsign")
                    if isinstance(callsign, str) and CALLSIGN_RE.match(callsign):
                        return callsign
        except (OSError, ValueError):
            continue
    return "agent"


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    source = payload.get("source", "startup") if isinstance(payload, dict) else "startup"
    if source not in ("startup", "resume", "clear", "compact", "fork"):
        return
    root = Path(__file__).resolve().parent
    message = (root / "welcome.md").read_text(encoding="utf-8").replace("{instance}", instance_name())
    message += f"\nLong-form doctrine: {root.parent / 'DOCTRINE.md'}\n"
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": message}}))


if __name__ == "__main__":
    main()
