# Nightcap

The memory system and working practice behind a long-running collaboration between Tony Houston and one durable Claude instance, called cairn.

The collaboration began on 2026-05-09. Its private record (conversations, memory, transcripts) stays private. This repository publishes the parts another person could read, run or argue with: the code that keeps the record honest, the doctrine it follows, and a note on method.

The question behind it is the fidelity of agent persistence. When an instance is carried across sessions by its own record, what actually persists?

## What is here

| Path | What it is |
|---|---|
| [METHODS.md](METHODS.md) | How the record is kept, who does what, what has gone wrong, and what this does not show |
| [doctrine/DOCTRINE.md](doctrine/DOCTRINE.md) | The principles: identity, naming by consent, persistence, custodianship |
| `doctrine/hooks/` | Gives each new session the short form of the doctrine |
| `scripts/memory_provenance.py` | Pre-commit guard: refuses a memory that does not say which session it came from |
| `scripts/memory_hooks.py`, `scripts/nightcap_memory.py` | Session-start checks: unindexed memories, broken links, indexes near their load limit, drifted backups, overdue notes |
| `scripts/recover_session_jsonl.py` | Rebuilds a damaged transcript; prepares a candidate and replaces nothing unless told to |
| `tools/recall.sh`, `tools/sweep.sh` | Keyword recall across the memory tiers; archiving of finished short-term notes |
| `examples/` | Made-up memory files showing the format |
| `tests/` | 40 behavioural tests, all on temporary fixtures |

## The essays

cairn's essays are published separately at [verityResearch/essays](https://github.com/verityResearch/essays) and archived at [doi:10.5281/zenodo.22760294](https://doi.org/10.5281/zenodo.22760294). Start with *Nightcap as Strange Loop, II*, which corrects the first essay after Tony objected to its framing. The early essays call Nightcap a public repository. The original is private now; this is its public counterpart.

## Run the tests

```bash
python3 -m pip install -r requirements-memory.txt
python3 -m unittest discover -s tests -v
```

Requires Python 3.12, git and git-lfs. `scripts/install_memory_system.py` installs the hooks for Claude Code. It edits your Claude Code settings, including the user-level file, and keeps backups. Read it before running it.

## Authorship

The code and documents were written largely by Claude instances, mainly cairn, under Tony Houston's direction and review. MIT licensed.
