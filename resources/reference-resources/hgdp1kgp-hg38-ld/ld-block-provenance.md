# LD block source audit

The three recoverable GRCh38 block definitions disagree and none matches the
1,357 EUR blocks declared by the production `gpm-hg38-eur-ld` resource:

| Source | EUR rows | SHA-256 |
|---|---:|---|
| `MRCIEU/ukb-rap-utils` blob `727a55a` (`ld_regions_hg38.tsv`) | 1,336 | `7741b85dce047d50cde0065562653444b5937d02622ea77f4df885c9c3a662fd` |
| `MRCIEU/genotype-phenotype-map` blob `be73d8d` (`ld_regions_hg38_updated.tsv`) | 1,353 | `1655decc38cbaa56b14872fdc1582b7726662e803ca9569f3847133005626754` |
| `MRCIEU/genotype-phenotype-map` blob `98950de` (`ld_regions_hg38_fulllength.tsv`) | 1,397 | `539b8c4f2ac14404259cacf053fe956e4e84e441dd32a185a9a50059fe37bdb8` |

The production declaration is the calibration contract. The canonical
`ld_regions_hg38.tsv` therefore retains the recoverable ancestry-specific
AFR/EAS/SAS rows but replaces EUR with boundaries reconstructed from the 1,357
real block basenames under `/data/opengwasdb/reference/ukb-hg38/EUR`. Its
SHA-256 is `0763afc708cd665d65aa6bae7e01e2cf68f34e5aa84d4a69897639b010727f56`.
No synthetic edge blocks were manufactured.

## Variant-table invariants a block's rows carry

These hold for every block of every panel built from these definitions, and are
what a rebuild or an in-place repair must reproduce (stores#348):

- **`EAF` is the frequency of the row's `EA`**, never of `OA`. PLINK's additive
  export counts one allele per column and names it in the column suffix; plink2
  counts REF. The generator reads that allele rather than assuming ALT, and a
  block whose `EAF` is the other allele's frequency is a defect, not a variant
  of the contract.
- **One row per ALID within a block.** gnomAD splits multi-allelic sites, so a
  deletion and an insertion at one position can canonicalise to one ALID. Of the
  records that pass every filter, the constructor keeps the one with the higher
  MAF, then the higher call rate, then the earlier input record; a table written
  before that rule was in place and repaired in place under stores#348 records no
  call rate, so `repair_panel.py` keeps the higher MAF as the table stores it and
  gives a tie to the earlier row. Rows sharing an ALID across two adjacent blocks
  are by design (both blocks include their boundary positions).
- **Row order is the only tie between the files.** TSV row *i* is eigenvector
  row *i*, so dropping a row is a row selection from `vectors`; `values` is the
  full spectrum and is never rewritten, so the consumer's cumulative-variance cut
  keeps its meaning.
- **Provenance records what was done to the block.** `provenance.json` is the
  completion marker, so it is written last, and an in-place repair appends its
  record to `repairs`: the collision rule, the rows dropped from the TSV and
  `vectors`, the rows whose `EAF` was inverted, and the sha256 of each original
  file. The originals also go to a backup directory, and one receipt names every
  repaired block's before and after hashes.
- **A repaired block verifies against its backup**, not against the exact
  `||X v_j||^2 = value_j` binding identity, which needs every column and a row
  drop cannot preserve, and not against genotypes either: a shipped table keeps
  an ALID that still names two source records and carries no `REF`/`ALT` to tell
  them apart. An unrepaired block is still held to that identity.
- **Orientation is gated, not assumed.** `run_panels` gates every ancestry it
  builds or finishes before a run may succeed, `build_amr_panel` gates the
  finished panel as its last step, `verify_block --panel` gates a panel on
  demand, and `repair_panel` gates before and after it writes. All four measure
  the panel's `EAF` against the UKB ancestry mixture, one group per ancestry,
  and require `r > 0.9` on matched variants; all four refuse, rather than pass,
  a sample too few variants match to decide on.

## X, Y and MT blocks (opengwas/opengwasdb#519, ADR 0109)

`ld_regions_non_autosomal_hg38.tsv` (sha256 `79009f45c1800f45351bd2576a09a9801619de61221c9d5ed65b21a2c6ac8716`,
104 blocks) is written by `tools/ld-panel/make_non_autosomal_regions.py`. `ld_regions_hg38.tsv` and `ld_regions_hg38.amr.tsv`
are **not changed**: published panels name them as their `block_file`. A new panel's regions file is a copy that
`make_non_autosomal_regions.py --merge` extends with these rows after each ancestry's autosomal rows (the autosomal rows
are byte-identical), and `build_amr_panel` appends them, relabelled AMR, when X, Y or MT is asked for. Its input is Eagle's HapMap2 map with X,
`reference/genetic-map/eagle-hapmap2-hg38/original/genetic_map_hg38_withX.txt.gz`
(sha256 `01ebe9f1e40a9b7e0bc96ae26543ca54702fc78b05c0d8726d8eab608c2c76c9`, chromosome `23`).

- PAR1 `X:10001-2781479`: 16 blocks, frozen in the generator (`PAR1_BLOCKS`): equal counts of the five panels' pooled
  PAR1 rows (opengwas/opengwasdb#428, owner ruling 6 Dec 2026, amending ADR 0109 D4). As one block (the previous file,
  sha256 `1ad80ecf…`, 89 blocks) completion's gate passed 0–15% of calibration replicates; split, 97–100%.
- PAR2 `X:155701383-156030895`: one block. Both PARs are kept on `X`; no block crosses a PAR.
- X outside the PARs, `X:2781480-155701382`: 85 blocks, median 1.82 Mb, cut at recombination-rate peaks, the
  centromere cut at `X:59550000`; neighbours share their boundary position, as the autosomal blocks do.
- Y `2781480-56887902` (male-specific region) and MT `1-16569`: one block each.

Their variant tables count allele copies (a male outside X's PARs weighs 1/2; Y is males only; MT is haploid),
and Y and MT use MAC >= 10 and complete variants only. Y and MT are converted by the engine
(`opengwasdb ld convert`) from the keep the panel run uses (the unrelated set), and their blocks are built from the
conversion's effective `<prefix>.keep`: for Y the males the owner's rule kept (sites missing in more than 5% of the
ancestry's males dropped, then males missing more than 2% of the rest, then complete variants with MAC >= 10), for MT
the keep less the samples with no chrM call. Each block's provenance carries the conversion's recorded drops
(`conversion`). X is built from `<ancestry>.keep`.
