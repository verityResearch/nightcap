#!/usr/bin/env python3
"""Prepare a verified JSONL recovery inside the owning record repository.

The default preserves the original and prepares a candidate. --apply replaces an
unchanged, inactive transcript only after full JSONL and LFS-object validation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from nightcap_memory import atomic_write

POINTER = re.compile(rb"\Aversion https://git-lfs.github.com/spec/v1\r?\noid sha256:([a-f0-9]{64})\r?\nsize ([0-9]+)\r?\n")


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    result = subprocess.run(["git", "-C", str(repo), *args], input=data,
                            capture_output=True, timeout=60,
                            env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "0"})
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip())
    return result.stdout


def validate_jsonl(data: bytes) -> int:
    count = 0
    for number, line in enumerate(data.splitlines(), 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("session records must be JSON objects")
        except (ValueError, UnicodeError) as exc:
            raise ValueError(f"Invalid JSONL record at line {number}: {exc}") from exc
        count += 1
    if not count:
        raise ValueError("Recovery contains no JSONL records")
    return count


def active_session(session_id: str, sessions_dir: Path) -> bool:
    for state in sessions_dir.glob("*.json"):
        try:
            record = json.loads(state.read_text())
            sid = record.get("sessionId", record.get("session_id"))
            if sid != session_id:
                continue
            pid = int(record.get("pid", state.stem))
            os.kill(pid, 0)
            return True
        except (OSError, ValueError, AttributeError):
            continue
    return False


def recover(source: Path, backup_root: Path | None = None, apply: bool = False,
            sessions_dir: Path | None = None) -> dict:
    if source.is_symlink() or not source.is_file():
        raise ValueError("Recovery requires an existing regular transcript, not a symlink")
    source = source.resolve()
    original_stat = source.stat()
    original = source.read_bytes()
    backup_root = backup_root or source.parent / ".recovery-backups"
    backup_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = Path(tempfile.mkdtemp(prefix=f"{stamp}-{source.stem[:8]}-", dir=backup_root))
    atomic_write(backup / "01-original.jsonl", original)
    print(f"Original preserved at {backup / '01-original.jsonl'}", file=sys.stderr, flush=True)
    pointer = POINTER.match(original)
    if pointer is None:
        if original.startswith(b"version https://git-lfs.github.com/spec/v1"):
            raise ValueError("Malformed LFS pointer; original preserved, transcript unchanged")
        validate_jsonl(original)
        return {"status": "unchanged", "backup_dir": str(backup), "target": str(source)}

    # Discover Git only after the original is durable. Worktrees with a .git
    # file are supported by rev-parse, as are the per-project _session clones.
    repo = Path(git(source.parent, "rev-parse", "--show-toplevel").decode().strip())
    relative = source.relative_to(repo)
    pointer_bytes = original[:pointer.end()]
    appends = original[pointer.end():]
    atomic_write(backup / "02-appends.jsonl", appends)
    # Restore the exact object named by the damaged pointer, even if HEAD has
    # moved to a different object. Neither checkout nor the index is modified.
    restored = git(repo, "-c", "lfs.skipdownloaderrors=false", "lfs", "smudge", "--", str(relative), data=pointer_bytes)
    if hashlib.sha256(restored).hexdigest() != pointer[1].decode() or len(restored) != int(pointer[2]):
        raise ValueError("LFS object size/hash mismatch; original preserved, transcript unchanged")
    atomic_write(backup / "03-restored-object.jsonl", restored)
    validate_jsonl(restored)
    candidate = restored + (b"\n" if appends and not restored.endswith(b"\n") else b"") + appends
    candidate_path = backup / "04-candidate.jsonl"
    atomic_write(candidate_path, candidate)
    records = validate_jsonl(candidate)
    if apply:
        sessions_dir = sessions_dir or Path.home() / ".claude/sessions"
        if active_session(source.stem, sessions_dir):
            raise ValueError(f"Session is active; candidate retained at {candidate_path}. Stop it before applying recovery")
        current = source.stat()
        signature = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if source.is_symlink() or signature(current) != signature(original_stat) or source.read_bytes() != original:
            raise ValueError(f"Transcript changed during recovery; candidate retained at {candidate_path}")
        atomic_write(source, candidate, mode=original_stat.st_mode & 0o777)
    branch = git(repo, "branch", "--show-current").decode().strip()
    return {"status": "recovered" if apply else "prepared", "target": str(source),
            "repo": str(repo), "branch": branch, "backup_dir": str(backup),
            "candidate": str(candidate_path), "records": records}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session_id", nargs="?")
    parser.add_argument("project_slug", nargs="?",
                        default=str(Path(__file__).resolve().parent.parent)
                        .replace("/", "-").replace(".", "-"))
    parser.add_argument("--file", type=Path, help="Explicit transcript path")
    parser.add_argument("--projects-dir", type=Path, default=Path.home() / ".claude/projects")
    parser.add_argument("--sessions-dir", type=Path, default=Path.home() / ".claude/sessions")
    parser.add_argument("--backup-dir", type=Path, help="Parent for uniquely named recovery directories")
    parser.add_argument("--apply", action="store_true", help="Replace the stopped session's unchanged transcript with the validated candidate")
    args = parser.parse_args()
    if args.file:
        source = args.file
    else:
        if not args.session_id or not re.fullmatch(r"[0-9a-fA-F-]{36}", args.session_id):
            parser.error("Provide --file or a UUID session_id")
        if not re.fullmatch(r"[\w.-]+", args.project_slug) or args.project_slug in (".", ".."):
            parser.error("project_slug must be one directory name")
        source = args.projects_dir / args.project_slug / f"{args.session_id}.jsonl"
    try:
        print(json.dumps(recover(source, args.backup_dir, args.apply, args.sessions_dir), indent=2))
        return 0
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"Recovery failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
