- **`panel-frequency --fill-gaps` completes files that report an allele frequency on only some rows**
  (#640), which a MAF filter would otherwise thin silently. Every frequency the file reports is kept and
  marked `reported` in `frequency_source`; only the rows without one take the LD panel's. A file whose
  reported frequencies disagree with the panel is refused. It writes files only: no Store or bundle
  changes.
