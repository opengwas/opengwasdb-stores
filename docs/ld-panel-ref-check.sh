# Sourced by docs/ld-panel-x-y-mt-runbook.md: the before/after check that a regeneration
# leaves every existing entry under $REF as it was (opengwas/opengwasdb#428, #519).
# Needs `set -euo pipefail` in the caller; it avoids SIGPIPE (awk 'NR<=N', never head).
# Set REF (the tree) and CHECKS (an existing scratch directory) first. EXCLUDE defaults to
# panel-unrelated, or can be empty. NEW_OK is an awk regex of allowed new paths relative to REF.
#
#   ref_snapshot before ; trap ref_after_check EXIT ; ...steps... ; (the trap checks)
#
# The contents of the EXCLUDE directory are excluded. Every other entry must keep its inode,
# size, mtime, mode, link count and type. New entries may appear only at the paths in NEW_OK;
# $REF itself, and every directory above a new entry, may change its own size, mtime and link count.
# Bytes: hash every file selected by find -size -64M and up to 200 of the rest with a fixed seed.
# Same method as opengwasdb's scratch/519-mt/r2/runbook-panukb-x.sh.
EXCLUDE=${EXCLUDE-panel-unrelated}
NEW_OK=${NEW_OK:-'^(source/cohort_populations[.]sexed[.](tsv([.]complete)?|tmp)$|members/(AFR|EAS|EUR|SAS)[.](sex|males[.]keep)$|pgen/(AFR|EAS|EUR|SAS)/chr(X|Y|MT)[.]|derived(/|$))'}

ref_listing() {  # include the excluded directory itself so its creation accounts for its parent's changes
  find "$REF" -printf '%i\t%s\t%T@\t%m\t%n\t%y\t%P\n' \( -path "$REF/$EXCLUDE" -type d -prune -o -true \) \
    | sort -t$'\t' -k7
}
ref_hashed() {  # the small files and up to 200 of the larger ones, chosen once for both snapshots
  ( cd "$REF" && find . -path "./$EXCLUDE" -type d -prune -o -type f -size -64M -print | sort
    find . -path "./$EXCLUDE" -type d -prune -o -type f -size +63M -print | sort \
      | awk 'BEGIN { srand(519) } { printf "%.12f\t%s\n", rand(), $0 }' | sort -k1,1 | awk 'NR <= 200' | cut -f2- )
}
ref_snapshot() {  # $1: before or after; "after" hashes the paths "before" chose
  ref_listing > "$CHECKS/$1.find"
  if [[ $1 = before ]]; then ref_hashed > "$CHECKS/hashed.list"; fi
  # after: a file that is gone makes sha256sum fail; the comparison names it ("gone:"), so go on
  ( cd "$REF" && xargs -d '\n' sha256sum < "$CHECKS/hashed.list" ) > "$CHECKS/$1.sha256" || [[ $1 = after ]]
}
ref_compare() {  # the after listing against the before one, then the hashes
  awk -F'\t' -v ok="$NEW_OK" -v excluded="$EXCLUDE" '
    function is_excluded_dir(path, entry, fields) {
      split(entry, fields, "\t")
      return excluded != "" && path == excluded && fields[6] == "d"
    }
    function allowed(path, entry) { return path ~ ok || is_excluded_dir(path, entry) }
    NR == FNR { seen[$7] = $0; next }
    { aft[$7] = $0 }
    END {
      for (p in aft) if (!(p in seen) && allowed(p, aft[p])) { added++; parent[""] = 1; q = p; while (sub(/\/?[^\/]*$/, "", q) && q != "") parent[q] = 1 }
      for (p in aft) {
        if (!(p in seen)) { if (!allowed(p, aft[p])) { print "new, not named by the runbook: " p; bad = 1 } continue }
        split(seen[p], b, "\t"); split(aft[p], a, "\t")
        dir_grew = (a[6] == "d" && (p in parent || is_excluded_dir(p, aft[p])))
        if (a[1] != b[1] || a[4] != b[4] || a[6] != b[6] ||
            (!dir_grew && (a[2] != b[2] || a[3] != b[3] || a[5] != b[5]))) {
          print "changed: " p ": " b[1] " " b[2] " " b[3] " " b[4] " " b[5] " " b[6] " -> " a[1] " " a[2] " " a[3] " " a[4] " " a[5] " " a[6]; bad = 1 }
      }
      for (p in seen) if (!(p in aft)) { print "gone: " p; bad = 1 }
      if (!bad) printf "%d new entries, all at named paths\n", added
      exit bad
    }
  ' "$CHECKS/before.find" "$CHECKS/after.find" && cmp "$CHECKS/before.sha256" "$CHECKS/after.sha256"
}
ref_after_check() {  # run from `trap ... EXIT`: it runs even when a step failed
  local status=$?
  ref_snapshot after
  if ref_compare > "$CHECKS/compare.txt" 2>&1; then
    echo "existing entries unchanged ($(tail -n 1 "$CHECKS/compare.txt"))"
  else
    echo "existing entries CHANGED: see $CHECKS/compare.txt" >&2; status=1
  fi
  exit "$status"
}
