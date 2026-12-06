#!/usr/bin/env python3
"""Generate the X, Y and MT blocks of the HGDP+1kGP LD panels (opengwas/opengwasdb#519, ADR 0109).

The autosomal blocks were not computed here (`ld-block-provenance.md`), so there was no method to
re-run for X. These follow the owner's rulings on #519 and #428:

- **PAR1** `X:10,001-2,781,479`: 16 blocks, `PAR1_BLOCKS`, frozen (opengwas/opengwasdb#428, owner ruling
  6 Dec 2026, amending ADR 0109 D4). As one block, PAR1 held 11,003-18,164 panel rows; its components/n
  was the highest of any block (0.91-0.94) and completion's gate passed 0-15% of calibration replicates.
  Cut at equal counts of the five panels' pooled PAR1 rows, it passed 97-100% (opengwas/opengwasdb#428,
  owner-ruling comment). Contiguous, no shared position. Not derived from the map: HapMap II
  has no PAR1 point below 233 kb and is nearly flat over its densest stretch.
- **PAR2** `X:155,701,383-156,030,895`: one block. Both PARs are kept on `X` with their X positions
  (ADR 0109, D3). A block never crosses a PAR boundary.
- **X outside the PARs** `X:2,781,480-155,701,382`: cut at local recombination-rate peaks of Eagle's
  HapMap2 map with X (`genetic_map_hg38_withX.txt.gz`, chromosome `23`), about 1.8 Mb a block (~85),
  with the centromere (`X:58.1-61.0 Mb`) a boundary: one cut at its midpoint, `CENTROMERE_CUT`.
  Adjacent blocks share their boundary position, as the autosomal blocks do.
- **Y** one block over the male-specific region `Y:2,781,480-56,887,902`; **MT** one block `MT:1-16,569`.

Within an arm of length L, `round(L / TARGET)` blocks; each interior cut goes to the position, within
+/-40% of a block of the even spacing, whose recombination rate over +/-250 kb is highest (ties: the
lowest position), on a 10 kb grid. Deterministic: the same map gives the same bytes.

    python3 make_non_autosomal_regions.py --map MAP --out ld_regions_non_autosomal_hg38.tsv \
        [--merge ld_regions_hg38.tsv --ancestries AFR EAS EUR SAS]

`--merge` rewrites a regions file in place: its autosomal rows are kept verbatim and each ancestry's
X, Y and MT rows follow that ancestry's autosomes.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
from pathlib import Path

import numpy as np

from ld_registry.record import NON_AUTOSOMES
from opengwasdb.variants.ploidy import X_PARS, Y_PARS, span_zone

#: The PARs are the engine's. PAR1 is PAR1_BLOCKS and PAR2 one block; X outside them lies between; Y's
#: male-specific region lies between Y's own PARs.
PAR1, PAR2 = X_PARS
#: PAR1's 16 blocks, frozen: equal counts of the union of the AFR, AMR, EAS, SAS and EUR panels' PAR1 row
#: positions (20,832), 564-1,220 rows a block in each panel (opengwas/opengwasdb#428, "PAR1 split experiment",
#: pooled-16; owner ruling 6 Dec 2026). One boundary set for every panel.
PAR1_BLOCKS: list[tuple[str, int, int]] = [
    ("X", 10_001, 383_706), ("X", 383_707, 507_527), ("X", 507_528, 636_280), ("X", 636_281, 763_493),
    ("X", 763_494, 911_972), ("X", 911_973, 1_045_739), ("X", 1_045_740, 1_173_719), ("X", 1_173_720, 1_318_154),
    ("X", 1_318_155, 1_443_631), ("X", 1_443_632, 1_602_448), ("X", 1_602_449, 1_737_176), ("X", 1_737_177, 1_889_007),
    ("X", 1_889_008, 2_225_262), ("X", 2_225_263, 2_423_410), ("X", 2_423_411, 2_599_768), ("X", 2_599_769, 2_781_479),
]
X_NON_PAR = (PAR1[1] + 1, PAR2[0] - 1)
Y_MALE_SPECIFIC = (Y_PARS[0][1] + 1, Y_PARS[1][0] - 1)
MT = (1, 16_569)
#: The midpoint of the centromere, X:58.1-61.0 Mb.
CENTROMERE_CUT = 59_550_000
TARGET = 1_800_000
GRID = 10_000
WINDOW = 250_000
SLACK = 0.4

Block = tuple[str, int, int]


def _cuts(positions: np.ndarray, cm: np.ndarray, start: int, end: int) -> list[int]:
    """The interior cut positions of an arm from `start` to `end`."""
    n = max(1, round((end - start) / TARGET))
    spacing = (end - start) / n
    cuts: list[int] = []
    for i in range(1, n):
        ideal = start + i * spacing
        candidates = np.arange(round((ideal - SLACK * spacing) / GRID) * GRID,
                               round((ideal + SLACK * spacing) / GRID) * GRID + 1, GRID)
        rate = (np.interp(candidates + WINDOW, positions, cm) - np.interp(candidates - WINDOW, positions, cm))
        cuts.append(int(candidates[int(np.argmax(rate))]))
    return cuts


def checked(blocks: list[Block]) -> list[Block]:
    """The blocks, each shown to lie in one ploidy zone: ``span_zone`` refuses one that crosses a PAR boundary
    or lies in a PAR of Y (ADR 0109), so no block is written that the panel build would refuse."""
    for chrom, start, end in blocks:
        span_zone(chrom, start, end)
    return blocks


def non_autosomal_blocks(positions: np.ndarray, cm: np.ndarray) -> list[Block]:
    """Every X, Y and MT block, in order, from the map's X positions (bp) and genetic positions (cM)."""
    positions = np.asarray(positions, dtype=float)
    cm = np.asarray(cm, dtype=float)
    edges = [X_NON_PAR[0], *_cuts(positions, cm, X_NON_PAR[0], CENTROMERE_CUT), CENTROMERE_CUT,
             *_cuts(positions, cm, CENTROMERE_CUT, X_NON_PAR[1]), X_NON_PAR[1]]
    if (PAR1_BLOCKS[0][1], PAR1_BLOCKS[-1][2]) != PAR1 or any(
            a[2] + 1 != b[1] for a, b in zip(PAR1_BLOCKS, PAR1_BLOCKS[1:])):
        raise ValueError(f"PAR1_BLOCKS do not tile the engine's PAR1 {PAR1}")
    blocks: list[Block] = list(PAR1_BLOCKS)
    blocks += [("X", a, b) for a, b in zip(edges, edges[1:])]
    blocks += [("X", *PAR2), ("Y", *Y_MALE_SPECIFIC), ("MT", *MT)]
    return checked(blocks)


def read_map(path: Path) -> tuple[np.ndarray, np.ndarray]:
    """X's map points (chromosome `23` or `X`): positions and cM."""
    positions, cm = [], []
    with gzip.open(path, "rt") as fh:
        next(fh)
        for line in fh:
            chrom, pos, _, cmpos = line.split()
            if chrom in ("23", "X", "chrX"):
                positions.append(int(pos)); cm.append(float(cmpos))
    return np.array(positions), np.array(cm)


def render(blocks: list[Block]) -> str:
    return "chr\tstart\tend\n" + "".join(f"{c}\t{s}\t{e}\n" for c, s, e in blocks)


def generate(map_path: Path) -> str:
    return render(non_autosomal_blocks(*read_map(map_path)))


def read_blocks(path: Path) -> list[Block]:
    with path.open() as fh:
        return [(r["chr"], int(r["start"]), int(r["end"])) for r in csv.DictReader(fh, delimiter="\t")]


def extend_regions(rows: list[dict[str, str]], path: Path, ancestry: str, chromosomes: list[str]) -> list[dict[str, str]]:
    """`rows` (a regions file's), then `ancestry`'s blocks from `path` on the chromosomes asked for.

    Only when X, Y or MT is in `chromosomes`: a run over the autosomes is given its rows back, as read.
    """
    asked = set(chromosomes).intersection(NON_AUTOSOMES)
    if not asked: return rows
    fields = set(rows[0]) if rows else {"chr", "start", "end", "ancestry"}
    layout = {"boundary_layout": "EUR"} if "boundary_layout" in fields else {}
    return rows + [{"chr": c, "start": str(s), "end": str(e), "ancestry": ancestry, **layout}
                   for c, s, e in read_blocks(path) if c in asked]


def merge(path: Path, blocks: list[Block], ancestries: list[str]) -> None:
    """Rewrite a regions file with these blocks after each ancestry's autosomal rows."""
    with path.open(newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        fields = list(reader.fieldnames or [])
        rows = [r for r in reader if r["chr"] not in NON_AUTOSOMES]
    out: list[dict[str, str]] = []
    for ancestry in dict.fromkeys(r["ancestry"] for r in rows):
        out += [r for r in rows if r["ancestry"] == ancestry]
        if ancestry in ancestries:
            layout = {"boundary_layout": "EUR"} if "boundary_layout" in fields else {}
            out += [{"chr": c, "start": str(s), "end": str(e), "ancestry": ancestry, **layout} for c, s, e in blocks]
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fields, delimiter="\t", lineterminator="\n")
    writer.writeheader(); writer.writerows(out)
    path.write_text(buffer.getvalue())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--map", type=Path, required=True, help="genetic_map_hg38_withX.txt.gz")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--merge", type=Path, nargs="*", default=[], help="regions files to rewrite in place")
    ap.add_argument("--ancestries", nargs="+", default=["AFR", "EAS", "EUR", "SAS", "AMR"])
    args = ap.parse_args()
    text = generate(args.map)
    args.out.write_text(text)
    for path in args.merge:
        merge(path, read_blocks(args.out), args.ancestries)
    print(f"wrote {len(text.splitlines()) - 1} blocks to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
