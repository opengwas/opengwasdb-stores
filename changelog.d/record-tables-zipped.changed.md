- **A record's table over 50 MB is stored gzipped, as `<name>.tsv.gz`**, because GitHub refuses files
  over 100 MB ([ADR 0048](../docs/adr/0048-a-record-table-over-50-mb-is-stored-zipped.md)). Smaller
  tables stay plain text, and every checksum is still of the unzipped text. `ogstores.record_files`
  reads and writes both forms. OGS-00037's `analyses.tsv` and acquisition manifests are the first.
