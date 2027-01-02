#!/usr/bin/env python3
"""Join a study's per-chromosome BESD file sets into one and write its Acquisition Manifest (ADR 0036).

``build-ragged-besd`` reads one BESD file set, and a QTL study is often published as
one per chromosome. This joins them: the ``.epi`` and ``.esi`` lines are the originals'
own, in the order the prefixes are given, every SNP index is moved by the SNPs before
it, and every beta and SE is copied bit for bit. A SNP no probe references stays. A
probe with no associations is left out, and named in the pass lineage: it can be no
Analysis, and the builder takes every probe its ``.epi`` lists. Comment lines, which
opengwasdb skips, are neither counted nor copied. A probe named in two files is refused,
as is a file that is not SPARSE_FILE_TYPE_3 or whose tables do not fill it. The output is
never overwritten, and a refused join leaves none.

Every probe gets a row of the manifest (``manifest_generation.acquisition_manifest``),
all claiming the one joined file set. A row's lineage is the chromosome file set that
probe came from: its prefix, its ``.besd``'s sha256 and this tool's. Beside it,
``<manifest-stem>.meta.yaml`` holds every original member's size and sha256 and the
probe, SNP and association counts of each original and of the join.

Usage:
    python3 -m manifest_generation.providers.besd.acquire \\
        --source-pattern '/data/.../BrainMeta-cis-eQTL/chr{}' --chromosomes 1-22 \\
        --out-prefix /data/.../full --source-url <where it is published> \\
        --out <acquisition manifest>
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

import numpy as np
import yaml

from manifest_generation.acquisition_manifest import (
    ACQUISITION_MANIFEST,
    BESD_MEMBERS,
    COLUMNS,
    load_acquisition_manifest,
    members_text,
    pass_lineage_path,
)
from manifest_generation.connector_tsv import FreezeError, write_connector
from manifest_generation.providers.eqtlgen.acquire import member_identity
from manifest_generation.source_inventory import atomic_write, duplicate_values, sha256_file
from ogstores import record_files

READY_STATUS = "ok"
SPARSE_3 = 3
HEADER_WORDS = 16
#: Where the offsets start: after the fixed header and ``val_num``.
OFFSETS_AT = HEADER_WORDS * 4 + 8
#: Table entries copied at a time.
COPY_ENTRIES = 1 << 25
WRITTEN = {
    "source_analysis_id", "status", "location", "bytes", "sha256", "original_location",
    "original_sha256", "reformat_tool", "source_probe_id", "members", "source_url",
}
COLUMNS_WRITTEN: tuple[str, ...] = tuple(column for column in COLUMNS if column in WRITTEN)


class AcquisitionError(FreezeError):
    """The chromosome file sets cannot be joined, or the output already exists."""


@dataclass(frozen=True)
class ChromosomeBesd:
    """One original file set: its probes (``kept``: those with associations), and its tables on disk."""

    prefix: Path
    probes: tuple[str, ...]
    kept: np.ndarray
    sample_size: int
    n_snps: int
    offsets: np.ndarray
    rows: np.ndarray
    values: np.ndarray

    @classmethod
    def open(cls, prefix: Path) -> ChromosomeBesd:
        """Read ``prefix``'s tables, refusing a file whose own counts do not describe it."""
        besd = Path(f"{prefix}.besd")
        probes = tuple(line.split("\t")[1].strip() for line in _lines(Path(f"{prefix}.epi")))
        n_snps = len(_lines(Path(f"{prefix}.esi")))
        if not besd.is_file():
            raise AcquisitionError(f"BESD member file not found: {besd}")
        size = besd.stat().st_size
        n_offsets = 2 * len(probes) + 1
        rows_at = OFFSETS_AT + 8 * n_offsets
        if size < rows_at:
            raise AcquisitionError(f"{besd}: {size} bytes cannot hold {len(probes)} probes")
        magic, sample_size = (int(word) for word in np.fromfile(besd, "<i4", count=2))
        if magic != SPARSE_3:
            raise AcquisitionError(f"{besd}: file type {magic}, not {SPARSE_3} (sparse)")
        n_values = int(np.fromfile(besd, "<u8", count=1, offset=OFFSETS_AT - 8)[0])
        offsets = np.fromfile(besd, "<u8", count=n_offsets, offset=OFFSETS_AT)
        if size != rows_at + 8 * n_values or int(offsets[-1]) != n_values or offsets[0] != 0:
            raise AcquisitionError(f"{besd}: {size} bytes, which its {n_values} values do not fill")
        if (offsets[1:] < offsets[:-1]).any():
            raise AcquisitionError(f"{besd}: its probe offsets go backwards")
        blocks = np.diff(offsets)
        if (blocks[::2] != blocks[1::2]).any():
            raise AcquisitionError(f"{besd}: a probe has unequal numbers of betas and SEs")
        if not n_values:
            raise AcquisitionError(f"{besd}: no associations")
        rows = np.memmap(besd, "<u4", "r", rows_at, (n_values,))
        values = np.memmap(besd, "<f4", "r", rows_at + 4 * n_values, (n_values,))
        return cls(Path(prefix), probes, blocks[::2] > 0, sample_size, n_snps, offsets, rows, values)

    @property
    def kept_probes(self) -> list[str]:
        return [probe for probe, kept in zip(self.probes, self.kept) if kept]

    @property
    def counts(self) -> dict[str, int]:
        return {"probes": len(self.probes), "snps": self.n_snps, "associations": len(self.values) // 2}


def _joined_counts(parts: Sequence[ChromosomeBesd]) -> dict[str, int]:
    return {
        "probes": sum(len(part.kept_probes) for part in parts),
        "snps": sum(part.n_snps for part in parts),
        "associations": sum(part.counts["associations"] for part in parts),
    }


def _lines(path: Path) -> list[str]:
    """The data lines: not the blank and comment lines opengwasdb's reader skips."""
    if not path.is_file():
        raise AcquisitionError(f"BESD member file not found: {path}")
    lines = path.read_text(encoding="utf-8").split("\n")
    return [line for line in lines if line.strip() and not line.strip().startswith("#")]


def join(parts: Sequence[ChromosomeBesd], out_prefix: Path) -> None:
    """Write ``parts`` as one SPARSE_FILE_TYPE_3 file set at ``out_prefix``."""
    repeated = duplicate_values(probe for part in parts for probe in part.probes)
    if repeated:
        raise AcquisitionError(f"probe(s) in more than one file: {', '.join(repeated[:10])}")
    snp_base = np.cumsum([0] + [part.n_snps for part in parts])
    value_base = np.cumsum([0] + [len(part.values) for part in parts], dtype="<u8")
    offsets = np.concatenate(
        [np.zeros(1, "<u8"), *(
            # An empty probe's two offsets repeat the one before them.
            part.offsets[1:][np.repeat(part.kept, 2)] + base for part, base in zip(parts, value_base)
        )]
    )
    # SMR's header: the type, the sample size, the SNPs and the probes; -9 is "not given".
    header = np.full(HEADER_WORDS, -9, "<i4")
    sample_sizes = {part.sample_size for part in parts}
    header[:4] = (
        SPARSE_3, sample_sizes.pop() if len(sample_sizes) == 1 else -9, snp_base[-1],
        sum(int(part.kept.sum()) for part in parts),
    )
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    with open(f"{out_prefix}.besd", "xb") as out:
        header.tofile(out)
        value_base[-1:].astype("<u8").tofile(out)
        offsets.astype("<u8").tofile(out)
        for part, base in zip(parts, snp_base):
            for start in range(0, len(part.rows), COPY_ENTRIES):
                block = np.asarray(part.rows[start:start + COPY_ENTRIES])
                if int(block.max()) >= part.n_snps:
                    raise AcquisitionError(f"{part.prefix}.besd: a SNP index past its .esi")
                (block + np.uint32(base)).astype("<u4").tofile(out)
        for part in parts:
            for start in range(0, len(part.values), COPY_ENTRIES):
                np.asarray(part.values[start:start + COPY_ENTRIES]).tofile(out)
    for suffix in (".epi", ".esi"):
        with open(f"{out_prefix}{suffix}", "x", encoding="utf-8", newline="\n") as text:
            for part in parts:
                lines = _lines(Path(f"{part.prefix}{suffix}"))
                kept = part.kept if suffix == ".epi" else [True] * len(lines)
                text.writelines(f"{line}\n" for line, keep in zip(lines, kept) if keep)


def acquire(source_prefixes: Sequence[Path], out_prefix: Path, out: Path, *, source_url: str) -> Path:
    """Join ``source_prefixes`` at ``out_prefix`` and write the manifest at ``out``."""
    out_prefix, out = Path(out_prefix), Path(out)
    with _reserved(out):
        return _acquire(source_prefixes, out_prefix, out, source_url)


@contextlib.contextmanager
def _reserved(out: Path) -> Iterator[None]:
    """Hold the manifest's name: a second run for it, even at another prefix, is refused before it writes."""
    out.parent.mkdir(parents=True, exist_ok=True)
    name = out.with_name(f".{out.name}.acquiring")
    with name.open("a") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AcquisitionError(f"another run is acquiring {out}") from None
        try:
            yield
        finally:
            name.unlink(missing_ok=True)


def _acquire(source_prefixes: Sequence[Path], out_prefix: Path, out: Path, source_url: str) -> Path:
    outputs = [Path(f"{out_prefix}{suffix}") for suffix in BESD_MEMBERS] + [out, pass_lineage_path(out)]
    held = [path for path in outputs if record_files.stored(path).exists()]
    if held:
        raise AcquisitionError(f"{held[0]} exists: a recorded acquisition is not rewritten")
    parts = [ChromosomeBesd.open(Path(prefix)) for prefix in source_prefixes]
    try:
        _write(parts, out_prefix, out, source_url)
    except FileExistsError:  # another run is writing here: its files, not this one's
        raise
    except BaseException:
        for path in outputs:  # none existed, so each is this run's
            path.unlink(missing_ok=True)
        record_files.zipped(out).unlink(missing_ok=True)
        raise
    return out


def _write(parts: Sequence[ChromosomeBesd], out_prefix: Path, out: Path, source_url: str) -> None:
    join(parts, out_prefix)
    with ThreadPoolExecutor(8) as pool:
        originals = list(pool.map(member_identity, [part.prefix for part in parts]))
    members = member_identity(out_prefix)
    tool = f"manifest_generation.providers.besd.acquire sha256:{sha256_file(Path(__file__))}"
    shared = {
        "status": READY_STATUS, "location": str(out_prefix),
        "bytes": str(members[".besd"]["bytes"]), "sha256": members[".besd"]["sha256"],
        "members": members_text(members), "reformat_tool": tool, "source_url": source_url,
    }
    rows = [
        {**shared, "source_analysis_id": probe, "source_probe_id": probe,
         "original_location": str(part.prefix), "original_sha256": original[".besd"]["sha256"]}
        for part, original in zip(parts, originals) for probe in part.kept_probes
    ]
    write_connector(out, ACQUISITION_MANIFEST, COLUMNS_WRITTEN, rows)
    load_acquisition_manifest(out)
    _write_pass_lineage(out, out_prefix, members, parts, originals, tool, source_url)


def _write_pass_lineage(
    out: Path, out_prefix: Path, members: Mapping[str, Any], parts: Sequence[ChromosomeBesd],
    originals: Sequence[Mapping[str, Any]], tool: str, source_url: str,
) -> None:
    n_rows = sum(len(part.kept_probes) for part in parts)
    document = {
        "acquisition_manifest": str(out),
        "sha256": record_files.sha256(out),
        "rows": n_rows,
        "readiness_counts": {READY_STATUS: n_rows},
        "written_by": tool,
        "joined_from": [
            {"prefix": str(part.prefix), "members": dict(original), "counts": part.counts}
            for part, original in zip(parts, originals)
        ],
        "joined": {"prefix": str(out_prefix), "members": dict(members), "counts": _joined_counts(parts)},
        "probes_without_associations": [
            probe for part in parts for probe, kept in zip(part.probes, part.kept) if not kept
        ],
        "source_url": source_url,
    }
    atomic_write(pass_lineage_path(out), yaml.safe_dump(document, sort_keys=False, width=100))


def chromosome_names(text: str) -> list[str]:
    """``1-22,X`` as ``["1", ..., "22", "X"]``."""
    names: list[str] = []
    for item in text.split(","):
        first, _, last = item.partition("-")
        names += [str(n) for n in range(int(first), int(last) + 1)] if last else [first]
    return names


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source-pattern", required=True, help="the original prefixes, {} the chromosome")
    parser.add_argument("--chromosomes", default="1-22", help="e.g. 1-22,X")
    parser.add_argument("--out-prefix", required=True, type=Path, help="the joined file set to write")
    parser.add_argument("--source-url", required=True, help="where the source is published")
    parser.add_argument("--out", required=True, type=Path, help="the Acquisition Manifest to write")
    args = parser.parse_args(argv)
    if "{}" not in args.source_pattern:
        parser.error("--source-pattern has no {} for the chromosome")
    prefixes = [Path(args.source_pattern.replace("{}", c)) for c in chromosome_names(args.chromosomes)]
    try:
        acquire(prefixes, args.out_prefix, args.out, source_url=args.source_url)
    except (FreezeError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Acquisition Manifest {args.out} written for {args.out_prefix}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
