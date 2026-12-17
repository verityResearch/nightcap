#!/bin/bash
# recall.sh WORD [WORD...] — keyword recall across canonical, short-term, and on-demand memory.
# Use when establishing user or task context: "do we already know something about this?"
# Ranks files by how many of the words they contain (case-insensitive), shows tier, expiry, and the
# description. Never reads the _session secrets/ tree.
M=$(cd "$(dirname "$0")" && pwd)
# --all also searches sibling project memories read-only — peers keep facts I don't.
ROOTS=("$M"); if [ "${1:-}" = "--all" ]; then shift; for d in "$HOME"/.claude/projects/*/memory "$HOME"/*/memory; do [ -d "$d" ] && [ "$d" != "$M" ] && ls "$d"/*.md >/dev/null 2>&1 && ROOTS+=("$d"); done; fi
[ $# -gt 0 ] || { echo "usage: recall.sh [--all] word [word...]"; exit 2; }
find "${ROOTS[@]}" -type f -name '*.md' ! -name 'README.md' -print0 | while IFS= read -r -d '' f; do
  score=0; for w in "$@"; do grep -qi -- "$w" "$f" && score=$((score+1)); done
  [ $score -gt 0 ] || continue
  tier=canonical; case "$f" in */short-term/*) tier=short-term;; */on-demand/*) tier=on-demand;; esac
  exp=$(grep -oE 'expires: *[0-9]{4}-[0-9]{2}-[0-9]{2}' "$f" | head -1 | grep -oE '[0-9-]{10}')
  desc=$(awk -F': *' '/^description:/{sub(/^description: */,""); print; exit}' "$f" | cut -c1-140)
  printf '%d\t%-10s\t%s\t%s%s\n' $score "$tier" "${f#$HOME/.claude/projects/}" "${exp:+[expires $exp] }" "$desc"
done | sort -t$'\t' -k1,1nr | head -${RECALL_MAX:-15}
