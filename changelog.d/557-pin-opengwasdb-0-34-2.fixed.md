- **The staged OGS-00011 0.4.0 build moves its opengwasdb pin from v0.33.0 to
  v0.34.2, and ogquery from 0.11 to 0.12 (opengwas/opengwasdb#554,
  opengwas/opengwasdb-stores#589).** Under v0.33.0 the build stopped in Pass 2
  after 27 hours on `X:155730815:C:T`. A declared row whose own spelling formed no
  CPRA (GRCh38's REF is T; the harmoniser declared C) found the entry of a
  lower-case, undeclared spelling of the same Routing Key that GCST007090–92
  placed, and the build refused it. v0.34.2 drops such a row as `ref_mismatch`,
  as it does when no other spelling is placed, and changes no placed route.
  Between v0.33.0 and v0.34.2 the engine otherwise changed only its LD and
  clumping code; ogquery 0.12 is the version v0.34 requires, and it reads format
  0.3.0.
