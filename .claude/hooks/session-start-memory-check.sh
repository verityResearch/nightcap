#!/usr/bin/env bash
# The shared Python implementation honors NIGHTCAP_MEMORY_DIR.
set -euo pipefail
repo_root="${NIGHTCAP_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
exec python3 "$repo_root/scripts/memory_hooks.py" session-start
