- **AMR panel builds require an explicit `--out`** (opengwas/opengwasdb#519).
  Supply a writable path outside the published OGL-00017 panel. The CLI refuses
  the published directory and its descendants, including paths that resolve
  there through a symlink.
