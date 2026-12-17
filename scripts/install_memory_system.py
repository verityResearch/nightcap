#!/usr/bin/env python3
"""Install Nightcap's source-backed hooks while preserving existing configuration."""
from __future__ import annotations

import argparse
import fcntl
import json
import shlex
import sys
import tempfile
from pathlib import Path

from memory_provenance import git, seed_registry
from nightcap_memory import REPO_ROOT, atomic_write, memory_directory

MARKER = "# nightcap-memory-provenance-v1"


def register(settings: dict, event: str, matcher: str, command: str, basename: str) -> None:
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("settings.hooks must be an object")
    groups = hooks.setdefault(event, [])
    if not isinstance(groups, list):
        raise ValueError(f"settings.hooks.{event} must be a list")
    remaining = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            raise ValueError(f"Malformed {event} hook configuration")
        retained = [h for h in group["hooks"] if not (isinstance(h, dict) and
                    basename in h.get("command", ""))]
        if retained:
            remaining.append({**group, "hooks": retained})
    remaining.append({"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": 10}]})
    hooks[event] = remaining


def install(repo: Path, memory: Path, user_settings: Path, project_settings: Path) -> dict:
    repo = repo.resolve()
    memory = memory.resolve()
    record = Path(git(memory, "rev-parse", "--show-toplevel").decode().strip())
    if memory != record / "memory":
        raise ValueError("The provenance guard requires canonical memory at <record-repository>/memory")
    plans = {}

    def plan(path, data, mode=None):
        before = path.read_bytes() if path.exists() else None
        wrong_mode = mode is not None and path.exists() and path.stat().st_mode & 0o777 != mode
        if before != data or wrong_mode:
            plans[path] = (before, data, mode)

    session_hook = repo / ".claude/hooks/session-start-memory-check.sh"
    advisory = repo / ".claude/hooks/pre-tool-use-memory-index-check.sh"
    doctrine = repo / "doctrine/hooks/on-session-start.sh"
    for path in (session_hook, advisory, doctrine, repo / "scripts/memory_provenance.py"):
        if not path.is_file():
            raise ValueError(f"Missing hook implementation: {path}")

    for target, is_user in [(user_settings, True), (project_settings, False),
                            (record / ".claude/settings.json", False)]:
        settings = json.loads(target.read_text()) if target.exists() else {}
        if not isinstance(settings, dict):
            raise ValueError(f"Settings must be a JSON object: {target}")
        if is_user:
            register(settings, "PreToolUse", "Bash", f"bash {shlex.quote(str(advisory))}", advisory.name)
        else:
            register(settings, "SessionStart", ".*", f"bash {shlex.quote(str(session_hook))}", session_hook.name)
            register(settings, "SessionStart", ".*", f"bash {shlex.quote(str(doctrine))}", "doctrine/hooks/on-session-start.sh")
        plan(target, (json.dumps(settings, indent=2) + "\n").encode())

    hooks_path = Path(git(record, "rev-parse", "--path-format=absolute", "--git-path", "hooks").decode().strip())
    configured = git(record, "config", "--get", "core.hooksPath", required=False).decode().strip()
    if configured:
        configured_path = Path(configured).expanduser()
        hooks_path = configured_path if configured_path.is_absolute() else record / configured_path
        # A shared hooksPath must not receive a guard tied to one repository.
        if not hooks_path.resolve().is_relative_to(record):
            raise ValueError(f"Shared core.hooksPath needs an explicit integration: {hooks_path}")
    hook = hooks_path / "pre-commit"
    previous = hooks_path / "pre-commit.before-nightcap"
    old = hook.read_bytes() if hook.exists() else b""
    if old and MARKER.encode() not in old:
        if previous.exists():
            raise ValueError(f"Existing pre-commit backup must be reviewed before replacing: {previous}")
        plan(previous, old, hook.stat().st_mode & 0o777)
    wrapper = ("#!/bin/sh\n" + MARKER + "\nset -eu\n" +
               f"if [ -x {shlex.quote(str(previous))} ]; then\n  {shlex.quote(str(previous))} \"$@\"\nfi\n" +
               f"exec python3 {shlex.quote(str(repo / 'scripts/memory_provenance.py'))} " +
               f"--repo {shlex.quote(str(record))} --persist-registry\n")
    plan(hook, wrapper.encode(), 0o755)

    # Keep the _session copy useful if it is launched directly after recovery.
    for source in (session_hook, advisory):
        target = record / ".claude/hooks" / source.name
        wrapper = f"#!/bin/sh\n# Installed from Nightcap's maintained source.\nexec bash {shlex.quote(str(source))} \"$@\"\n"
        plan(target, wrapper.encode(), 0o755)
    draft = record / ".claude/hooks/session-start-refine.sh"
    if draft.exists():
        # Repair the existing draft's selection logic without enabling snapshots.
        wrapper = ("#!/bin/sh\n# DRAFT: not registered. Read only this session's snapshot.\nset -eu\n" +
                   f"exec python3 {shlex.quote(str(repo / 'scripts/session_refine.py'))} " +
                   f"--snapshot-dir {shlex.quote(str(record / '.claude/pre-compact-snapshots'))}\n")
        plan(draft, wrapper.encode(), 0o755)
    backup = None
    if plans:
        backup_root = Path(git(record, "rev-parse", "--path-format=absolute", "--git-path",
                               "nightcap-memory-system-backups").decode().strip())
        backup_root.mkdir(parents=True, exist_ok=True)
        backup = Path(tempfile.mkdtemp(prefix="memory-system-", dir=backup_root))
        inventory = {}
        for number, (path, (before, _, _)) in enumerate(plans.items()):
            if before is not None:
                name = f"{number:02d}-{path.name}"
                atomic_write(backup / name, before)
                inventory[str(path)] = name
        atomic_write(backup / "manifest.json", (json.dumps(inventory, indent=2) + "\n").encode())
        for path, (before, after, mode) in plans.items():
            current = path.read_bytes() if path.exists() else None
            if current != before:
                raise ValueError(f"Configuration changed during installation; retry after review: {path}")
            atomic_write(path, after, mode)
    # Does not stage or commit real memory. The Git hook includes the registry
    # with the next successful memory commit, preserving all other staging.
    lock_path = Path(git(record, "rev-parse", "--path-format=absolute", "--git-path", "nightcap-provenance.lock").decode().strip())
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ids = seed_registry(record)
    return {"changed_paths": [str(path) for path in plans], "backup_dir": str(backup) if backup else None,
            "registry_ids": len(ids), "pre_commit": str(hook)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    parser.add_argument("--memory-dir", type=Path, default=memory_directory())
    parser.add_argument("--user-settings", type=Path, default=Path.home() / ".claude/settings.json")
    parser.add_argument("--project-settings", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(install(args.repo, args.memory_dir, args.user_settings,
                                 args.project_settings or args.repo / ".claude/settings.json"), indent=2))
        return 0
    except (OSError, ValueError) as exc:
        print(f"Memory system installation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
