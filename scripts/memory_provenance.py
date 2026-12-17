#!/usr/bin/env python3
"""Require valid provenance on every added or edited staged memory."""
from __future__ import annotations

import argparse
import fcntl
import re
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import yaml

from nightcap_memory import atomic_write, is_content_memory

REGISTRY = ".provenance/registry"
# Files written before the guard existed carry no session id, and the registry holds no evidence to
# recover one. Inventing an id to satisfy validation is forbidden, so such a file could not be edited
# at all -- 54 of 342 memories were frozen that way. This sentinel asserts "origin genuinely unknown"
# rather than a false id, and it is NOT an escape hatch: check() verifies the claim against Git
# history, so it is accepted only on a file that already exists in HEAD without valid provenance.
LEGACY_SENTINEL = "legacy-unknown"


class UniqueLoader(yaml.SafeLoader):
    pass


def unique_mapping(loader, node, deep=False):
    pairs = loader.construct_pairs(node, deep=deep)
    result = {}
    for key, value in pairs:
        if not isinstance(key, str) or key in result:
            raise ValueError("Frontmatter keys must be unique strings")
        result[key] = value
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)


def git(repo: Path, *args: str, required: bool = True) -> bytes:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=30)
    if required and result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip())
    return result.stdout if result.returncode == 0 else b""


def normalize_id(value: object, *, allow_legacy: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError("originSessionId must be a UUID string")
    if value == LEGACY_SENTINEL:
        if allow_legacy:
            return LEGACY_SENTINEL
        raise ValueError(f"originSessionId {LEGACY_SENTINEL!r} is only valid on a pre-existing memory")
    normalized = str(UUID(value))
    if normalized != value.lower():
        raise ValueError("originSessionId must use the hyphenated UUID form")
    return normalized


def frontmatter(data: bytes) -> str | None:
    text = data.decode("utf-8")
    match = re.match(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", text, re.S)
    return match[1] if match else None


def provenance(data: bytes, *, allow_legacy: bool = False) -> dict:
    block = frontmatter(data)
    if block is None:
        raise ValueError("Missing YAML frontmatter")
    obj = yaml.load(block, Loader=UniqueLoader)
    if not isinstance(obj, dict):
        raise ValueError("Frontmatter must be an object")
    metadata = obj.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be an object")
    result = {}
    for key in ("originSessionId", "cross-project-move", "reason"):
        if key in obj and key in metadata and obj[key] != metadata[key]:
            raise ValueError(f"Conflicting top-level and metadata.{key}")
        result[key] = obj.get(key, metadata.get(key))
    result["originSessionId"] = normalize_id(result["originSessionId"], allow_legacy=allow_legacy)
    return result


def registry_ids(data: bytes) -> set[str]:
    return {normalize_id(line.strip()) for line in data.decode().splitlines()
            if line.strip() and not line.lstrip().startswith("#")}


def local_ids(repo: Path) -> set[str]:
    ids = set()
    for path in repo.iterdir():
        if not ((path.name.endswith(".jsonl") and path.is_file()) or (path / "subagents").is_dir()):
            continue
        try:
            ids.add(normalize_id(path.stem if path.name.endswith(".jsonl") else path.name))
        except ValueError:
            pass
    return ids


def committed_ids(repo: Path) -> set[str]:
    """Bootstrap only from established Git history, never newly staged memories."""
    ids = set()
    paths = git(repo, "ls-tree", "-r", "--name-only", "-z", "HEAD", "--", "memory", required=False)
    for raw in paths.split(b"\0"):
        if not raw:
            continue
        name = raw.decode()
        if not is_content_memory(Path(name).name):
            continue
        data = git(repo, "show", f"HEAD:{name}")
        try:
            info = provenance(data)
            if info["cross-project-move"] is not True:
                ids.add(info["originSessionId"])
        except (ValueError, yaml.YAMLError):
            # Old unquoted descriptions can break YAML. Seed only unambiguous
            # UUID fields inside their existing fenced frontmatter, never prose.
            block = frontmatter(data) or ""
            if re.search(r"^\s*cross-project-move:", block, re.M):
                # Do not turn an ambiguous imported record into local evidence.
                continue
            matches = re.findall(r"^\s*originSessionId:\s*['\"]?([0-9a-fA-F-]{36})['\"]?\s*$", block, re.M)
            if len(set(matches)) == 1:
                try:
                    ids.add(normalize_id(matches[0]))
                except ValueError:
                    pass
    return ids


def legacy_claim_is_true(repo: Path, name: str) -> bool:
    """Only a memory already committed WITHOUT valid provenance may claim legacy origin.

    A new file is absent from HEAD, so it cannot use the sentinel to skip provenance. A file whose
    committed version already carries a real UUID cannot downgrade to it either. Once a file is
    marked legacy the mark persists, which is what keeps it editable.
    """
    data = git(repo, "show", f"HEAD:{name}", required=False)
    if not data:
        return False
    try:
        provenance(data)
    except (ValueError, yaml.YAMLError):
        return True
    return False


def seed_registry(repo: Path) -> set[str]:
    path = repo / REGISTRY
    previous = registry_ids(path.read_bytes()) if path.exists() else set()
    ids = previous | local_ids(repo) | committed_ids(repo)
    atomic_write(path, ("\n".join(sorted(ids)) + "\n").encode(), mode=0o644)
    return ids


def staged_changes(repo: Path):
    fields = git(repo, "diff", "--cached", "--name-status", "-z", "--find-renames=100%",
                 "--diff-filter=ACMRTD").split(b"\0")
    cursor = 0
    while cursor < len(fields) and fields[cursor]:
        status = fields[cursor].decode()
        name = fields[cursor + 1].decode()
        cursor += 2
        old_name = name
        if status[0] in "RC":
            name = fields[cursor].decode()
            cursor += 1
        yield status[0], old_name, name


def check(repo: Path, persist: bool = False) -> int:
    changes = list(staged_changes(repo))
    def in_memory(name):
        return Path(name).parts[:1] == ("memory",)
    def content_memory(name):
        path = Path(name)
        # A README.md in a tier subdirectory (short-term/, on-demand/) documents the tier.
        return in_memory(name) and path.suffix == ".md" and (
            is_content_memory(path.name) if path.parent == Path("memory") else path.name != "README.md")
    memory_changes = [(s, old, name) for s, old, name in changes
                      if content_memory(name) and s != "D"]
    registry_changed = any(name == REGISTRY for _, _, name in changes)
    has_memory_change = any(in_memory(name) or in_memory(old) for _, old, name in changes)
    if not has_memory_change and not registry_changed:
        return 0
    baseline = git(repo, "show", f"HEAD:{REGISTRY}", required=False)
    established = committed_ids(repo)
    allowed = registry_ids(baseline) | established | local_ids(repo)
    # The installer seeds this file before its first commit. Only IDs independently
    # witnessed in established memory or session records can enter that first seed.
    staged_registry = git(repo, "show", f":{REGISTRY}", required=False)
    errors = []
    legacy_marked = 0
    if registry_changed:
        proposed = registry_ids(staged_registry)
        if not registry_ids(baseline) <= proposed:
            errors.append("The provenance registry is append-only")
        if proposed - allowed:
            errors.append("Registry additions must come from local sessions or established memory")
    for status, old_name, name in memory_changes:
        mode = git(repo, "ls-files", "--stage", "--", name).split(maxsplit=1)[0]
        if mode != b"100644" and mode != b"100755":
            errors.append(f"{name}: memory must be a regular staged file")
            continue
        data = git(repo, "show", f":{name}")
        try:
            info = provenance(data, allow_legacy=True)
            if info["originSessionId"] == LEGACY_SENTINEL:
                # A rename carries its history under the old path.
                if not legacy_claim_is_true(repo, old_name if status in "RC" else name):
                    raise ValueError(
                        f"originSessionId {LEGACY_SENTINEL!r} is only valid on a memory already "
                        "committed without valid provenance; a new or already-provenanced file "
                        "needs a real session id")
                legacy_marked += 1
            elif info["originSessionId"] not in allowed:
                if not (info["cross-project-move"] is True and isinstance(info["reason"], str)
                        and info["reason"].strip()):
                    raise ValueError("Foreign originSessionId needs cross-project-move: true and a nonempty reason")
        except (ValueError, yaml.YAMLError) as exc:
            errors.append(f"{name}: {exc}")
    if errors:
        print("Memory provenance rejected:\n" + "\n".join(errors), file=sys.stderr)
        return 1
    if persist:
        # Stage only the guard's append-only registry; preserve all other partial
        # staging. This makes newly observed IDs durable with the memory commit.
        atomic_write(repo / REGISTRY, ("\n".join(sorted(allowed)) + "\n").encode(), mode=0o644)
        git(repo, "add", "--", REGISTRY)
    suffix = f" ({legacy_marked} with unknown pre-guard origin)" if legacy_marked else ""
    print(f"Memory provenance: validated {len(memory_changes)} added or edited memories{suffix}.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--seed-registry", action="store_true")
    parser.add_argument("--persist-registry", action="store_true")
    args = parser.parse_args()
    try:
        repo = Path(git(args.repo, "rev-parse", "--show-toplevel").decode().strip())
        lock_path = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "nightcap-provenance.lock").decode().strip())
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if args.seed_registry:
                print(f"Seeded {len(seed_registry(repo))} established session IDs at {repo / REGISTRY}")
                return 0
            return check(repo, args.persist_registry)
    except (ValueError, OSError, yaml.YAMLError) as exc:
        print(f"Memory provenance: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
