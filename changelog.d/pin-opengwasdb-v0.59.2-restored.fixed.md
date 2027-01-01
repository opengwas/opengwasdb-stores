- **The engine is opengwasdb v0.59.2 again.** Pull request 732 was made from an older
  `pixi.lock` and its merge put v0.57.2 back. That version has no `--indel-references`, so the
  BrainMeta (OGS-00034) and Broadaway (OGS-00035) releases could not be built from `main`.
