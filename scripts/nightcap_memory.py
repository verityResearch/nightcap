"""Shared storage boundaries and index discovery for Nightcap's record layer."""
from __future__ import annotations

import os
import fnmatch
import re
import tempfile
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_NAMES = {"MEMORY.md", "CATALOG.md", "INBOX.md", "README.md", "SHORT-TERM.md"}


def project_slug(path: Path) -> str:
    """Claude Code names a project directory after its checkout path with every '/' and '.'
    replaced by '-'. Mirrors mnemescape record_layer.project_slug so both agree."""
    return str(Path(path).resolve()).replace("/", "-").replace(".", "-")


def memory_directory(required: bool = False) -> Path:
    # Derived from this checkout rather than hardcoded. A hardcoded slug
    # survived a change of user account as a path that no
    # longer existed, so this hook surfaced nothing for eight days while looking healthy.
    path = Path(os.environ.get("NIGHTCAP_MEMORY_DIR") or
                Path.home() / ".claude/projects" / project_slug(REPO_ROOT) / "memory")
    path = path.expanduser().resolve()
    if required and not path.is_dir():
        raise FileNotFoundError(f"Canonical memory directory is unavailable: {path}")
    return path


def contained_path(root: Path, path: Path) -> Path:
    root = root.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Path is outside its corpus root: {path.name}")
    return resolved


def markdown_path(root: Path, name: str) -> Path:
    """Accept a basename, never an absolute path, traversal, or escaping symlink."""
    if not isinstance(name, str) or not re.fullmatch(r"[\w][\w .-]*", name):
        raise ValueError("Expected a Markdown basename, without directory components")
    if not name.endswith(".md"):
        name += ".md"
    return contained_path(root, root / name)


def markdown_files(root: Path, pattern: str = "*.md") -> list[Path]:
    files = []
    for path in sorted(root.glob(pattern)):
        try:
            contained_path(root, path)
        except ValueError:
            continue
        if path.is_file():
            files.append(path)
    return files


def is_content_memory(name: str) -> bool:
    return name.endswith(".md") and name not in INDEX_NAMES and not name.startswith("MEMORY-")


def resolve_source(source: str, repo_root: Path, memory_root: Path | None = None) -> Path:
    path = Path(source)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Source must be a relative corpus path: {source}")
    if path.parts and path.parts[0] == "memory":
        root = memory_root if memory_root is not None else memory_directory(required=True)
        return contained_path(root, root.joinpath(*path.parts[1:]))
    return contained_path(repo_root, repo_root / path)


# MEMORY.md states these itself: the root index must stay under 24 KB because a fresh session loads it
# whole, and topic files under ~30 KB. The failure is SILENT -- the index grows, a new session simply
# never sees the tail, with no error. Warn before the cliff, not after.
ROOT_INDEX_LIMIT = 24 * 1024
TOPIC_INDEX_LIMIT = 30 * 1024
INDEX_WARN_FRACTION = 0.85
# Only markdown LINK targets, never bare filenames in prose: indexes legitimately mention CLAUDE.md,
# README.md and absent-by-design names, and matching those would manufacture failures.
LINK_TARGET = re.compile(r"\]\(([^)#]+\.md)(?:#[^)]*)?\)")


def index_limit(name: str) -> int:
    return ROOT_INDEX_LIMIT if name == "MEMORY.md" else TOPIC_INDEX_LIMIT


def index_sizes(root: Path) -> list[dict]:
    """Index files at or near their load limit. Reported, never acted on."""
    report = []
    for path in sorted(markdown_files(root, "MEMORY*.md")) + [markdown_path(root, n) for n in ("SHORT-TERM.md", "CATALOG.md")]:
        if not path.is_file():
            continue
        size = path.stat().st_size
        limit = index_limit(path.name)
        if size >= limit * INDEX_WARN_FRACTION:
            report.append({"name": path.name, "size": size, "limit": limit,
                           "fraction": round(size / limit, 3), "over": size >= limit})
    return report


def index_missing_targets(root: Path) -> list[dict]:
    """Index links whose target file does not exist -- the inverse of `unindexed`, which catches a
    renamed or moved memory that the index still points at."""
    missing = []
    for path in sorted(markdown_files(root, "MEMORY*.md")) + [markdown_path(root, n) for n in ("SHORT-TERM.md", "CATALOG.md", "INBOX.md")]:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for target in LINK_TARGET.findall(text):
            if target.startswith(("http://", "https://", "/")):
                continue
            try:
                resolved = contained_path(root, root / target)
            except ValueError:
                missing.append({"index": path.name, "target": target, "reason": "escapes the memory root"})
                continue
            if not resolved.is_file():
                missing.append({"index": path.name, "target": target, "reason": "no such file"})
    return missing


LFS_PATTERN_LINE = re.compile(r"^\s*(\S+)\s+[^\n]*filter=lfs", re.M)
LARGE_FILE_BYTES = 50 * 1024 * 1024
TRANSCRIPT_LFS_PATTERN = re.compile(r"^\s*\*\.jsonl\s+.*\bfilter=lfs\b", re.MULTILINE)


RECOVERY_DIR_ENV = "NIGHTCAP_RECOVERY_DIR"
DEFAULT_RECOVERY_DIR = Path.home() / "BACKUP-extracted" / "recovered-memories"


def preserved_copy_status(root: Path | None = None) -> dict:
    """Preserved copies that have drifted from their live originals. Reported, never acted on.

    Rationale: a backup is only trustworthy at the moment it was last compared. On 2026-11-05 a
    preserved handover copy had drifted 28 lines behind its original because corrections were
    appended to the live file after copying -- so the backup still carried a conclusion that had
    since been retracted, and read as authoritative. Written an hour after I recorded the rule
    "an assurance about a backup is only true when you last checked it", which is why this is a
    check rather than another memory.

    Reads `handoffs/*/manifest.json`: {"copies": {"<copy filename>": "<live path>"}}.
    A missing original is reported, not treated as drift -- the copy may be the only record left.

    Also compares `tools/*` against the same-named file in TOOLS_LIVE_DIR (~/bin by
    default). Added 2026-11-05 because this function reported CLEAN while
    two committed tools sat 21 and 75 lines behind
    ~/bin -- the committed copies still carried two bugs fixed that morning, so a restore
    from the record would have reinstalled both faults. A manifest-only check cannot see
    drift in a directory that has no manifest, which is most of them.
    """
    import hashlib
    import json as _json
    root = root if root is not None else memory_directory()
    # tools_checked/tools_unpaired are reported so a clean result also states its
    # coverage. "clean" with no coverage figure is what let 21 and 75 lines of drift in
    # tools/ sit unreported: the check was honest and looking at nothing.
    status = {"handoffs": str(root.parent / "handoffs"), "checked": 0,
              "tools_checked": 0, "tools_unpaired": 0,
              "drifted": [], "missing_original": [], "errors": []}
    base = root.parent / "handoffs"
    # NOTE: do NOT return early here. The tools/ comparison below is independent of
    # handoffs/, and an early return made this function silently skip it whenever no
    # handover existed -- which is the normal case, and exactly how 21 and 75 lines of
    # drift in tools/ went unreported by the check written to catch drift.
    have_handoffs = base.is_dir()

    def digest(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    try:
        for manifest in sorted(base.glob("*/manifest.json")) if have_handoffs else []:
            try:
                copies = (_json.loads(manifest.read_text(encoding="utf-8")) or {}).get("copies") or {}
            except ValueError as exc:
                status["errors"].append(f"{manifest.parent.name}/manifest.json is not valid JSON: {exc}")
                continue
            for name, live in copies.items():
                copy = manifest.parent / name
                original = Path(os.path.expanduser(live))
                if not copy.is_file():
                    status["errors"].append(f"{manifest.parent.name}: preserved copy missing: {name}")
                    continue
                if not original.is_file():
                    status["missing_original"].append(
                        {"set": manifest.parent.name, "copy": name, "original": str(original)})
                    continue
                status["checked"] += 1
                if digest(copy) != digest(original):
                    status["drifted"].append(
                        {"set": manifest.parent.name, "copy": name, "original": str(original)})
        if status["drifted"]:
            status["errors"].append(
                "Preserved copies have drifted from their originals (a stale copy reads as "
                "authoritative): " + ", ".join(f"{d['set']}/{d['copy']}" for d in status["drifted"]))
    except OSError as exc:
        status["errors"].append(str(exc))
    # tools/ has no manifest: pair by filename against the live directory.
    tools_dir = root.parent / "tools"
    live_dir = Path(os.environ.get("TOOLS_LIVE_DIR") or (Path.home() / "bin"))
    if tools_dir.is_dir():
        for copy in sorted(tools_dir.iterdir()):
            if not copy.is_file():
                continue
            live = live_dir / copy.name
            if not live.is_file():
                status["tools_unpaired"] += 1
                continue          # no live counterpart: the copy may be the only record
            status["tools_checked"] += 1
            try:
                if digest(copy) != digest(live):
                    status["drifted"].append({"copy": str(copy), "original": str(live)})
                    status["errors"].append(
                        "tools/%s has drifted from %s; a restore would reinstall the older "
                        "version." % (copy.name, live))
            except OSError as exc:
                status["errors"].append(f"could not compare tools/{copy.name}: {exc}")

    return status


def recovery_adoption_status(root: Path | None = None, recovery: Path | None = None) -> dict:
    """Recovered memories that were never adopted or cited. Reported, never acted on.

    Rationale: recovery is three steps, not two -- find, extract, ADOPT. On 2026-11-04 one of
    ten files in the recovery directory was neither adopted into canonical memory nor cited by
    any canonical file: a feedback memory carrying a safety
    constraint. It survived on disk and influenced nothing, and a session asserted twice that
    it did not exist. An extracted file that nothing points at is functionally lost.

    `adopted` means a canonical memory of that name exists; `cited` means some canonical file
    mentions the name. Anything that is neither is invisible to a future session.
    """
    root = root if root is not None else memory_directory()
    if recovery is None:
        env = os.environ.get(RECOVERY_DIR_ENV)
        recovery = Path(env) if env else DEFAULT_RECOVERY_DIR
    status = {"recovery": str(recovery), "present": False,
              "adopted": [], "cited": [], "orphaned": [], "errors": []}
    if not recovery.is_dir():
        return status                      # no recovery directory is the normal case
    status["present"] = True
    if not root.is_dir():
        status["errors"].append(f"Canonical memory directory is unavailable: {root}")
        return status
    try:
        canonical = markdown_files(root)
        names = {p.name for p in canonical}
        corpus = ""
        for path in canonical:
            try:
                corpus += path.read_text(encoding="utf-8")
            except OSError:
                continue
        for path in sorted(recovery.glob("*.md")):
            stem = path.stem
            if path.name in names:
                status["adopted"].append(stem)
            elif stem in corpus:
                status["cited"].append(stem)
            else:
                status["orphaned"].append(stem)
        if status["orphaned"]:
            status["errors"].append(
                "Recovered memories neither adopted nor cited, so invisible to a future "
                "session: " + ", ".join(status["orphaned"]))
    except (OSError, ValueError) as exc:
        status["errors"].append(str(exc))
    return status


def record_layer_status(root: Path | None = None) -> dict:
    """Whether the record checkout can still store a transcript. Reported, never acted on.

    Rationale: on 2026-09-10 `.gitattributes` was deleted while legitimately excluding one
    transcript, taking the global `*.jsonl filter=lfs` line with it as collateral. Eight weeks
    of commits then reported success while transcripts went in raw -- and GitHub rejects a
    non-LFS blob over 100 MB, so a long session's transcript could not be recorded at all. The
    failure is silent by nature, so it needs an assertion rather than a convention.

    Pure filesystem work, matching this module's character -- no git invocation.
    """
    root = root if root is not None else memory_directory()
    record = root.parent
    status = {"record": str(record), "lfs_pattern": False, "attributes": None,
              "unrepoed_siblings": [], "large_unmanaged": [], "errors": []}
    attributes = record / ".gitattributes"
    text = ""
    status["attributes"] = str(attributes)
    if not record.is_dir():
        status["errors"].append(f"Record checkout is unavailable: {record}")
        return status
    try:
        if not attributes.is_file():
            status["errors"].append(f"No .gitattributes in the record checkout: {attributes}")
        else:
            text = attributes.read_text(encoding="utf-8")
            status["lfs_pattern"] = bool(TRANSCRIPT_LFS_PATTERN.search(text))
            if not status["lfs_pattern"]:
                status["errors"].append(
                    "The record checkout does not declare `*.jsonl filter=lfs`; transcripts "
                    "will be committed raw and any over 100 MB will be rejected outright.")
        # Sibling project dirs holding transcripts outside any repository have no remote,
        # no provenance and no backup. Counted, not judged: some may be deliberate.
        parent = record.parent
        if parent.is_dir():
            for sibling in sorted(parent.iterdir()):
                if sibling == record or not sibling.is_dir() or (sibling / ".git").exists():
                    continue
                loose = sorted(sibling.glob("*.jsonl"))
                if loose:
                    status["unrepoed_siblings"].append(
                        {"dir": sibling.name, "transcripts": len(loose),
                         "bytes": sum(p.stat().st_size for p in loose)})

        # Declaring `*.jsonl filter=lfs` is necessary but not sufficient: anything else
        # large and tracked still goes in raw. Nightcap carries a 27.9 MB tool-result
        # `.txt` that this function used to pass clean, because it only asked whether the
        # jsonl pattern was *declared*. Threshold is 50 MB -- half GitHub's hard limit, so
        # the warning arrives while there is still room to act, not after a failed push.
        # Deliberately not 27 MB: a file that size is fine today, and a check that cries
        # about a non-problem gets ignored when it finds a real one.
        lfs_globs = LFS_PATTERN_LINE.findall(text)
        for path in record.rglob("*"):
            if ".git/" in str(path) + "/" or not path.is_file() or path.is_symlink():
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size < LARGE_FILE_BYTES or any(
                    fnmatch.fnmatch(path.name, g) for g in lfs_globs):
                continue
            status["large_unmanaged"].append(
                {"path": str(path.relative_to(record)), "bytes": size})
        for item in status["large_unmanaged"]:
            status["errors"].append(
                "%s is %.1f MB and matches no `filter=lfs` pattern; it will be committed "
                "raw and the push fails outright past 100 MB."
                % (item["path"], item["bytes"] / 1048576))
    except OSError as exc:
        status["errors"].append(str(exc))
    return status


def index_status(root: Path | None = None) -> dict:
    root = root if root is not None else memory_directory()
    status = {"root": str(root), "unindexed": [], "inbox": False, "errors": [],
              "oversize": [], "missing_targets": []}
    if not root.is_dir():
        status["errors"].append(f"Canonical memory directory is unavailable: {root}")
        return status
    try:
        index = markdown_path(root, "MEMORY.md")
        if not index.is_file():
            status["errors"].append(f"Memory index is missing: {index}")
        indexes = markdown_files(root, "MEMORY*.md")
        text = "\n".join(p.read_text(encoding="utf-8") for p in indexes)
        # Match complete filename tokens, including old plain-text index entries.
        indexed = set(re.findall(r"(?<![\w.-])([\w.-]+\.md)(?![\w.-])", text))
        status["unindexed"] = [p.name for p in markdown_files(root)
                               if is_content_memory(p.name) and p.name not in indexed]
        status["inbox"] = markdown_path(root, "INBOX.md").is_file()
        status["oversize"] = index_sizes(root)
        status["missing_targets"] = index_missing_targets(root)
    except (OSError, ValueError) as exc:
        status["errors"].append(str(exc))
    return status


def atomic_write(path: Path, data: bytes, mode: int | None = None) -> None:
    """Replace a complete file on its filesystem; preserve existing permissions."""
    if path.is_symlink():
        raise ValueError(f"Refusing to replace symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
