- **`pixi run recomplete <id> --from-source` continues a stopped Hybrid build from its
  checkpoint** (opengwas/opengwasdb#367). It used to delete the checkpoint and build again
  whole, which on 1 January 2027 cost OGS-00011's rebuild 22 hours of reading. It now also
  continues a build that was killed outright, as a reboot does, and refuses saved files made
  by another plan, engine or input, changed study files included. Only `--start-afresh` deletes what an attempt saved, and
  `--dry-run` shows where a build would continue from. Returning to a published recipe
  keeps an open attempt at another release, which it used to delete.
