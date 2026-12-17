#!/bin/bash
# sweep.sh — archive status: done short-term items; never plain-delete.
# Expired items that are still open are NOT archived (2026-10-05: an open list was swept
# and its open items dropped off the live surface). They are listed for a decision:
# update the note, extend expires:, or set status: done.
set -euo pipefail
ST=$(cd "$(dirname "$0")" && pwd); M=$(dirname "$ST"); IDX=$M/SHORT-TERM.md; today=$(date +%F)
A=${ST_ARCHIVE:-$HOME/.claude/assets/short-term-archive}; REMOTE=${ST_REMOTE:-}   # optional user@host for a verified second copy
mkdir -p "$A"; out=()
for f in "$ST"/st_*.md; do [ -e "$f" ] || continue
  # works for block YAML and inline {type: ..., expires: ..., status: ...} frontmatter
  exp=$(grep -oE 'expires: *[0-9]{4}-[0-9]{2}-[0-9]{2}' "$f" | head -1 | grep -oE '[0-9]{4}-[0-9]{2}-[0-9]{2}' || true)
  st=$(grep -oE 'status: *[a-z]+' "$f" | head -1 | sed 's/status: *//' || true)
  if [[ "${st:-}" == done ]]; then out+=("$(basename "$f")")
  elif [[ -n "${exp:-}" && "$exp" < "$today" ]]; then echo "needs a call (expired $exp, still ${st:-open}): $(basename "$f")"; fi
done
[ ${#out[@]} -eq 0 ] && { echo "short-term: nothing done to archive"; exit 0; }
tarf="$A/short-term-$today-$(date +%H%M%S).tar.zst"
tar -I 'zstd -19 -T0' -cf "$tarf" -C "$ST" "${out[@]}"; (cd "$A" && sha256sum "$(basename "$tarf")" > "$(basename "$tarf").sha256")
if [ -n "$REMOTE" ] && scp -q "$tarf" "$tarf.sha256" "$REMOTE:backups/deep-store/" 2>/dev/null; then
  [ "$(ssh -o BatchMode=yes "$REMOTE" "sha256sum ~/backups/deep-store/$(basename "$tarf")" | cut -d' ' -f1)" = "$(cut -d' ' -f1 "$tarf.sha256")" ] || { echo "remote copy mismatch; keeping items"; exit 1; }
else echo "no remote copy; local archive only"; fi
tar -I zstd -tf "$tarf" >/dev/null
for n in "${out[@]}"; do rm -- "$ST/$n"; sed -i "/(short-term\/${n//./\\.})/d" "$IDX"; echo "archived $n"; done
cd "$M/.." && git add -A memory/short-term memory/SHORT-TERM.md && git commit -q -m "short-term: sweep ${#out[@]} item(s) to $(basename "$tarf")" && git push -q origin _session && echo "committed + pushed"
