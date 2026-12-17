#!/usr/bin/env python3
"""Read-only companion for the unwired _session compaction draft."""
import argparse
import json
import sys
from pathlib import Path

from memory_provenance import normalize_id
from nightcap_memory import contained_path


def select_snapshot(directory: Path, session_id: str) -> Path | None:
    session_id = normalize_id(session_id)
    candidates = []
    for path in directory.glob(f"*_{session_id}_*.jsonl"):
        try:
            contained_path(directory, path)
            if path.is_file():
                candidates.append(path)
        except (OSError, ValueError):
            continue
    return max(candidates, key=lambda p: (p.stat().st_mtime_ns, p.name), default=None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        payload = json.load(sys.stdin)
        if payload.get("source") != "compact":
            return
        latest = select_snapshot(args.snapshot_dir, payload.get("session_id"))
        message = (f"This session's pre-compaction record is at {latest}. Consult it when the summary omits needed detail."
                   if latest else "No pre-compaction snapshot was found for this session.")
    except (ValueError, AttributeError, OSError):
        message = "The compaction hook could not identify a snapshot for this session."
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": message}}))


if __name__ == "__main__":
    main()
