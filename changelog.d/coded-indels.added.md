- **`gwas-vcf-to-ssf --max-coded-alleles`** lets a GRCh37 GWAS-SSF file hold indels whose alleles are codes
  (`R`/`D`, `R`/`I` or numbers), up to the fraction given. Codes name no sequence, so those rows are listed as lost
  under a reason of their own. Without the option such a file is refused, as before.
