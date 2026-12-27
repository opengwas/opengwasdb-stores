- **The Catalog's `effect_scale_note`** (#643): "per SD, estimated from the
  study's SEs" on each Analysis whose latest recorded effect-scale correction
  divided it by the SD its own SEs imply (`divide_sd`), read from the
  Validation Record's `effect_scale_corrections`, never inferred from its
  cells. `NULL` on every other row.
