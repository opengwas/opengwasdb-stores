- **A replacement's licence correction is checked against the registry's licence tables, also at
  `emit --increment` (#647).** Emit checks a bundle it stages under `stores/.staging/`, and the
  check read the tables beside that staging folder, where there are none, so every licence
  correction was refused. The Increment check now takes the registry the bundle belongs to,
  staged or not. A missing licence directory, or a table that lists no licence, collection or
  study, is now an error that names the path wherever the tables are read: an absent table no
  longer reads as "no licence".
