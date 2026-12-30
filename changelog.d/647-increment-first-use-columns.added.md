- **An Increment can bring optional columns its bundle predates, so a Store built from one file format takes studies in another (#647).**
  OGS-00009's bundle has no `source_reader_capability`, `source_assembly` or
  `maf_threshold` column, so it could only take GRCh37 GWAS-VCF rows with no
  frequency floor. The rows of an Increment may now add these and the other
  optional source and filter columns; older rows get each column's default.
- **An Increment row whose file is on another assembly than the build would read it on is refused.**
  A GRCh38 file under an `hg19` default would otherwise be lifted over twice.
