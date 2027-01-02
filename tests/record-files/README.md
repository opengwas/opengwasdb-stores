# Record files test suite

Tests for `ogstores.record_files` (ADR 0048): a table over 50 MB is stored gzipped. Both forms of a
real Release Bundle and of a frozen Source Inventory give the same checks, checksums and rows; both
at once are refused; and every committed record file is in the form its size asks for.
