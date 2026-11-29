- **A Y or MT Genotype Store borrows its panel's main Store's PC Check**
  (opengwas/opengwasdb#519, ADR 0109 D5): its build passes `--pc-check-from <main Store>`
  (engine v0.30.0), and planning refuses a main Store that is not built, not of the panel,
  or that ran no check. Build main, then Y, then MT, with one `--out`. Its record carries
  `provenance.pc_check_from` and names its lender; a rebuild needs the main Store at its
  recorded path.
