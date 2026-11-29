- **A Y or MT Genotype Store borrows its panel's main Store's PC Check**
  (opengwas/opengwasdb#519, ADR 0109 D5): its build passes `--pc-check-from <main Store>`,
  and planning refuses a main Store that is not built, not of the panel, or that ran no
  check. Its record carries `provenance.pc_check_from` and names its lender. Needs an
  engine with `--pc-check-from` (opengwasdb#529); a real tiny Y build test runs only
  where one is installed.
