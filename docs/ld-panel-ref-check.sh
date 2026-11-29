# Sourced by docs/ld-panel-x-y-mt-runbook.md: the before/after check that a regeneration
# leaves every existing entry under $REF as it was (opengwas/opengwasdb#428, #519).
# Needs `set -euo pipefail` in the caller; it avoids SIGPIPE (awk 'NR<=N', never head).
# Set REF (the tree) and CHECKS (an existing scratch directory) first; optionally EXCLUDE (default
# panel-unrelated) and NEW_OK (an awk regex of the paths new entries may take, relative to REF).
#
#   ref_snapshot before ; trap ref_after_check EXIT ; ...steps... ; (the trap checks)
#
# `panel-unrelated/` (or `$EXCLUDE`, a path under $REF) is excluded: it is the new panel. Every other entry must keep its inode,
# size, mtime, mode, link count and type. New entries may appear only at the paths in NEW_OK;
# a directory that gains one of them may change its own size, mtime and link count.
# Bytes: sha256 of every file under 64 MB, and of 200 larger ones chosen with a fixed seed.
# Same method as opengwasdb's scratch/519-mt/r2/runbook-panukb-x.sh.
EXCLUDE=${EXCLUDE:-panel-unrelated}
NEW_OK=${NEW_OK:-'^(source/cohort_populations[.]sexed[.]tsv|source/gnomad[.]genomes[.]v3[.]1[.]2[.]hgdp_tgp[.]chrM[.]dense[.]vcf[.]bgz|members/[A-Z]+[.](sex|males[.]keep)$|pgen/[A-Z]+/chr(X|Y|MT)[.]|derived(/|$))'}

ref_listing() {  # every entry but the excluded one: inode, size, mtime, mode, link count, type, path
  find "$REF" -path "$REF/$EXCLUDE" -prune -o -printf '%i\t%s\t%T@\t%m\t%n\t%y\t%P\n' | sort -t$'\t' -k7
}
ref_hashed() {  # the paths to hash: every file under 64 MB, and 200 larger ones, the same 200 every time
  ( cd "$REF" && find . -path "./$EXCLUDE" -prune -o -type f -size -64M -print | sort
    find . -path "./$EXCLUDE" -prune -o -type f -size +63M -print | sort \
      | awk 'BEGIN { srand(519) } { printf "%.12f\t%s\n", rand(), $0 }' | sort -k1,1 | awk 'NR <= 200' | cut -f2- )
}
ref_snapshot() {  # $1: before or after; "after" hashes the paths "before" chose
  ref_listing > "$CHECKS/$1.find"
  if [[ $1 = before ]]; then ref_hashed > "$CHECKS/hashed.list"; fi
  # after: a file that is gone makes sha256sum fail; the comparison names it ("gone:"), so go on
  ( cd "$REF" && xargs -d '\n' sha256sum < "$CHECKS/hashed.list" ) > "$CHECKS/$1.sha256" || [[ $1 = after ]]
}
ref_compare() {  # the after listing against the before one, then the hashes
  awk -F'\t' -v ok="$NEW_OK" '
    NR == FNR { seen[$7] = $0; next }
    { aft[$7] = $0 }
    END {
      for (p in aft) if (!(p in seen) && p ~ ok) { added++; q = p; while (sub(/\/?[^\/]*$/, "", q) && q != "") parent[q] = 1 }
      for (p in aft) {
        if (!(p in seen)) { if (!(p ~ ok)) { print "new, not named by the runbook: " p; bad = 1 } continue }
        split(seen[p], b, "\t"); split(aft[p], a, "\t")
        dir_grew = (a[6] == "d" && (p in parent))
        if (a[1] != b[1] || a[4] != b[4] || a[6] != b[6] ||
            (!dir_grew && (a[2] != b[2] || a[3] != b[3] || a[5] != b[5]))) {
          print "changed: " p ": " b[1] " " b[2] " " b[3] " " b[4] " " b[5] " " b[6] " -> " a[1] " " a[2] " " a[3] " " a[4] " " a[5] " " a[6]; bad = 1 }
      }
      for (p in seen) if (!(p in aft)) { print "gone: " p; bad = 1 }
      printf "%d new entries, all at named paths\n", added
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
