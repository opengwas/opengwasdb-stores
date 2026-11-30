- **Refuse hard-linked files in staged write paths (#567).** Staged Store
  Release Build checks writable artifacts, records, metadata, scratch and
  declared outputs. It also checks the opened lock before updating it. The
  staged Analysis Catalog writer applies the same isolation to its own tree.
