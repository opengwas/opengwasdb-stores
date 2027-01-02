#!/usr/bin/env python3
"""Lift a study's GRCh37 files that all list the same variants, working each variant out once.

A proteomics study publishes thousands of files of one variant list: Sun et al. 2018's
3,283 hold the same 10,572,788 rows in the same order. ``gwas_vcf_to_ssf`` would lift that
list once a file. Here it is lifted once, as a table with an effect of one on every row, and
each file's own effects are then put on the result. A file whose variants are not exactly the
list's, row for row, is refused.

Such files also say less than ``gwas_vcf_to_ssf`` needs: ``other_allele`` need not be the
GRCh37 reference. ``orient`` works the reference out. A single-nucleotide variant's is read
from the GRCh37 sequence. An indel's cannot be, because both alleles often fit the sequence, so
``indel_references`` settles it from the population's common variants, and an indel it does not
settle is left out (``indel_reference_unsettled``).

Four steps, in the order their files need each other, all in one folder:

    python3 -m manifest_generation.shared_variants orient --source FILE --out-dir DIR \\
        --grch37 FASTA --byte-genome BYTES --chain CHAIN --common-variants TXT.gz --panel PANEL/EUR
    python3 -m manifest_generation.gwas_vcf_to_ssf --out-dir DIR/lifted ... DIR/shared.tsv.gz
    python3 -m manifest_generation.panel_frequency --out-dir DIR/filled ... DIR/lifted/shared.h.tsv.gz
    python3 -m manifest_generation.shared_variants apply --shared DIR --out-dir OUT --jobs N FILE...

``orient`` writes ``shared.tsv.gz``: REF as ``other_allele``, ``beta`` 1 where the file's effect
allele is ALT and -1 where it is REF, and ``p_value`` the row's number in the file. The two
middle steps carry those through, so a lifted row says which row it came from and whether its
effect turned round. The third is for files that report no allele frequency, and is left out
where the files report their own: they are then not for this tool, which would drop them.

``apply`` writes each file's ``<id>.h.tsv.gz`` and ``<id>.conversion.json``, the receipt
``lifted_originals`` reads. Its counts are the file's own: rows left out by ``orient`` and by
the lift, and rows that share one GRCh38 variant, of which none can be preferred
(``lifts_onto_another_row_s_variant``). ``panel_frequency`` in the receipt names the LD panel the frequencies are from.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from multiprocessing import get_context
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from manifest_generation.gwas_vcf_to_ssf import analysis_id
from manifest_generation.providers.besd.indel_references import (
    UNSETTLED_SUFFIX,
    NoIndelSettled,
    Resources,
    read_contig,
    write_table,
)
from manifest_generation.source_inventory import InventoryError, atomic_write, sha256_file

VERSION = 2
VARIANT = ("chromosome", "base_pair_location", "effect_allele", "other_allele")
VALUES = ("beta", "standard_error", "p_value")
UNSETTLED = "indel_reference_unsettled"
NEITHER = "neither_allele_is_grch37_reference"
COLLIDED = "lifts_onto_another_row_s_variant"
#: The other columns a file may have: what they say is not carried. Any further one, such as the
#: study's own frequency or sample size, is refused, because this tool would lose it.
NOT_CARRIED = ("variant_id", "rsid", "log(P)", "neg_log_10_p_value")
#: A beta that is no number, and has no sign to turn.
MISSING = ("", "NA", "na", "NaN", "nan", ".", "None", "#NA", "#N/A", "N/A", "NULL", "null")
NUMBER = r"^[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?$"


class SharedVariantError(InventoryError):
    """A file that was not lifted; no receipt of it is left in the output directory."""


def _csv():
    """pyarrow's CSV module, which only the workflow environment has."""
    import pyarrow.csv as csv
    return csv


def _header(path: Path) -> list[str]:
    with gzip.open(path, "rt", encoding="utf-8") as lines:
        return lines.readline().rstrip("\r\n").split("\t")


def _refuse_what_would_be_lost(path: Path) -> None:
    own = [name for name in _header(path) if name not in (*VARIANT, *VALUES, *NOT_CARRIED)]
    if own:
        raise SharedVariantError(f"{path} has {', '.join(own)}: it is not a file this tool is for")


def read_columns(path: Path, columns: Sequence[str]) -> dict[str, Any]:
    """Columns of a gzipped TSV as text, in file order."""
    import pyarrow as pa
    csv = _csv()
    header = _header(path)
    missing = [name for name in columns if name not in header]
    if missing:
        raise SharedVariantError(f"{path} has no column {', '.join(missing)}")
    table = csv.read_csv(
        pa.input_stream(str(path), compression="gzip"),
        read_options=csv.ReadOptions(use_threads=False, block_size=1 << 24),
        parse_options=csv.ParseOptions(delimiter="\t", quote_char=False),
        convert_options=csv.ConvertOptions(
            include_columns=list(columns), column_types={name: pa.string() for name in columns},
            strings_can_be_null=False,
        ),
    )
    return {name: table.column(name).combine_chunks() for name in columns}


def variants_sha256(columns: Mapping[str, Any]) -> str:
    """One digest of a file's variants, in its order and its spelling."""
    digest = hashlib.sha256()
    for name in VARIANT:
        array = columns[name]
        ends = np.frombuffer(array.buffers()[1], dtype=np.int32)[array.offset:array.offset + len(array) + 1]
        text = memoryview(array.buffers()[2])[ends[0]:ends[-1]] if len(array) else b""
        digest.update(len(array).to_bytes(8, "little"))
        digest.update(np.diff(ends).tobytes())
        digest.update(text)
    return digest.hexdigest()


def orient(source: Path, out_dir: Path, resources: Resources, *, workers: int = 1) -> dict[str, Any]:
    """Write ``shared.tsv.gz`` and its record from one file's variants."""
    out_dir.mkdir(parents=True, exist_ok=True)
    table, receipt = out_dir / "shared.tsv.gz", out_dir / "shared.orient.json"
    if receipt.exists():
        raise SharedVariantError(f"{receipt} exists: a recorded table is not rewritten")
    _refuse_what_would_be_lost(source)
    columns = read_columns(source, VARIANT)
    digest = variants_sha256(columns)
    chromosome, position, effect, other = (columns[name].to_pylist() for name in VARIANT)
    rows = [(_contig(c), int(p), e.upper(), o.upper()) for c, p, e, o in zip(chromosome, position, effect, other)]
    settled = _settle_indels(rows, out_dir, resources, workers)
    left: Counter[str] = Counter()
    sequence, loaded = b"", None
    for interrupted in out_dir.glob(f".{table.name}.*"):
        interrupted.unlink()
    descriptor, name = tempfile.mkstemp(prefix=f".{table.name}.", dir=out_dir)
    os.close(descriptor)
    partial = Path(name)
    with gzip.open(partial, "wt", encoding="ascii", compresslevel=3) as out:
        out.write("\t".join((*VARIANT, *VALUES)) + "\n")
        for number, (contig, start, alt, ref) in enumerate(rows, start=1):
            if set(alt + ref) - set("ACGTN"):
                raise SharedVariantError(f"{source}: row {number}: alleles {alt} and {ref} are not sequences")
            if contig != loaded:
                sequence, loaded = read_contig(resources.source_fasta, contig), contig
            if len(ref) != len(alt):
                reference = settled.get((contig, start, frozenset((ref, alt))))
                if reference is None:
                    left[UNSETTLED] += 1
                    continue
            else:
                there = sequence[start - 1:start - 1 + len(ref)].decode()
                reference = there if there in (ref, alt) else None
                if reference is None:
                    left[NEITHER] += 1
                    continue
            sign = "1"
            if reference == alt:
                ref, alt, sign = alt, ref, "-1"
            out.write(f"{contig}\t{start}\t{alt}\t{ref}\t{sign}\t1\t{number}\n")
    record = {
        "version": VERSION, "source_file": str(source), "source_sha256": sha256_file(source),
        "variants_sha256": digest, "rows_read": len(rows), "left_out": dict(sorted(left.items())),
        "output_sha256": sha256_file(partial),
    }
    os.chmod(partial, 0o644)
    os.replace(partial, table)
    # The receipt last: a table without one is an interrupted run's, and is written again.
    atomic_write(receipt, json.dumps(record, indent=2) + "\n")
    return record


def _contig(name: str) -> str:
    return {"23": "X", "24": "Y"}.get(name.removeprefix("chr"), name.removeprefix("chr"))


def _settle_indels(
    rows: Sequence[tuple[str, int, str, str]], out_dir: Path, resources: Resources, workers: int
) -> dict[tuple[str, int, frozenset[str]], str]:
    """The reference allele of each indel ``indel_references`` settles, by contig, position and allele pair.

    The files give no frequency, which ``nan`` says: only its first rule, a common variant of the
    population, can then settle an indel, because nothing is within 0.1 of ``nan``.
    """
    indels = [row for row in rows if len(row[2]) != len(row[3]) and set(row[2] + row[3]) <= set("ACGT")]
    if not indels:
        return {}
    esi, table = out_dir / "indels.esi", out_dir / "indels.indel-references.tsv.gz"
    atomic_write(esi, "".join(
        f"{contig}\t{contig}:{start}:{a1}:{a2}\t0\t{start}\t{a1}\t{a2}\tnan\n" for contig, start, a1, a2 in indels))
    table.unlink(missing_ok=True)
    Path(f"{table}{UNSETTLED_SUFFIX}").unlink(missing_ok=True)
    try:
        write_table(out_dir / "indels", table, resources, workers=workers)
    except NoIndelSettled:
        return {}
    settled: dict[tuple[str, int, frozenset[str]], str] = {}
    with gzip.open(table, "rt", encoding="utf-8") as lines:
        next(lines)
        for line in lines:
            contig, start, ref, alt = line.split("\t")[:4]
            settled[contig, int(start), frozenset((ref, alt))] = ref
    return settled


class Shared:
    """The lifted list: each output row's source row, whether its effect turned round, and its other cells."""

    def __init__(self, directory: Path) -> None:
        import pyarrow as pa
        import pyarrow.compute as pc

        self.oriented = json.loads((directory / "shared.orient.json").read_text(encoding="utf-8"))
        self.lift = json.loads((directory / "lifted" / "shared.conversion.json").read_text(encoding="utf-8"))
        self.fill = json.loads((directory / "filled" / "shared.frequency.json").read_text(encoding="utf-8"))
        table = directory / "filled" / "shared.h.tsv.gz"
        for what, have, want in (
            ("lift", self.lift["source_sha256"], self.oriented["output_sha256"]),
            ("panel frequencies", self.fill["source_sha256"], self.lift["output_sha256"]),
            ("table", sha256_file(table), self.fill["output_sha256"]),
        ):
            if have != want:
                raise SharedVariantError(f"{directory}: the {what} is not of the file the step before wrote")
        self.header = _header(table)
        columns = read_columns(table, self.header)
        lifted = len(columns["beta"])
        self.turned = pc.equal(columns["beta"], "-1")
        if pc.any(pc.invert(pc.is_in(columns["beta"], value_set=pa.array(["1", "-1"])))).as_py():
            raise SharedVariantError(f"{table}: an effect is neither 1 nor -1")
        self.source_row = pc.subtract(pc.cast(columns["p_value"], pa.int64()), 1)
        numbers = self.source_row.to_numpy()
        read = self.oriented["rows_read"]
        if len(np.unique(numbers)) != lifted or (lifted and not 0 <= numbers.min() <= numbers.max() < read):
            raise SharedVariantError(f"{table}: its row numbers are not distinct rows of the source")
        lost = Counter(self.oriented["left_out"]) + Counter(self.lift["lost_by_reason"])
        if read - sum(lost.values()) != lifted:
            raise SharedVariantError(f"{table}: {lifted} rows, not the {read} read less {sum(lost.values())} lost")
        once = _reached_once(columns)
        self.rows = pc.sum(once).as_py() or 0
        if not self.rows:
            raise SharedVariantError(f"{table}: no row is left")
        self.lost = dict(sorted((lost + Counter({COLLIDED: lifted - self.rows})).items()))
        self.turned, self.source_row = self.turned.filter(once), self.source_row.filter(once)
        self.cells = {name: column.filter(once) for name, column in columns.items() if name not in VALUES}
        source = read_columns(Path(self.oriented["source_file"]), VARIANT)
        if variants_sha256(source) != self.oriented["variants_sha256"]:
            raise SharedVariantError(f"{self.oriented['source_file']} does not hold the variants that were lifted")
        self.variants = source
        self.sha256 = sha256_file(directory / "filled" / "shared.frequency.json")


def _reached_once(columns: Mapping[str, Any]) -> Any:
    """Whether each lifted row's variant is no other row's.

    Two GRCh37 places can lift to one, and a source can list a variant twice. The region filter
    may keep one of the two rows, and a build then never sees that they disagree. So neither is
    kept, even where they agree: that loss is counted, and a wrong effect would not be.
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    key = pc.binary_join_element_wise(*(columns[name] for name in VARIANT), ":")
    counts = pc.value_counts(key)
    repeated = counts.field("values").filter(pc.greater(counts.field("counts"), 1))
    return pc.invert(pc.is_in(key, value_set=repeated)) if len(key) else pa.array([], pa.bool_())


def turned(values: Any, where: Any) -> Any:
    """Each number ``where`` says so with its sign changed, to the digits it was written with.

    Zero, a missing value and every other row stay as they are.
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    readable = pc.or_(pc.match_substring_regex(values, NUMBER), pc.is_in(values, value_set=pa.array(MISSING)))
    readable = pc.or_(readable, pc.invert(where))
    if not pc.all(readable, min_count=0).as_py():
        odd = values.filter(pc.invert(readable))[0].as_py()
        raise SharedVariantError(f"a beta, {odd!r}, is neither a number nor missing, so its sign cannot be turned")
    bare = pc.utf8_ltrim(values, "+-")
    flipped = pc.if_else(pc.starts_with(values, "-"), bare, pc.binary_join_element_wise("-", bare, ""))
    still = pc.invert(pc.match_substring_regex(values, r"^[+-]?[0-9.]*[1-9][0-9.]*([eE][+-]?[0-9]+)?$"))
    return pc.if_else(pc.and_not(where, still), flipped, values)


def apply_file(source: Path, out_dir: Path, shared: Shared) -> dict[str, Any]:
    """Write one file's effects on the lifted variants, and its receipt; an up-to-date one is not redone."""
    import pyarrow as pa
    import pyarrow.compute as pc

    name = analysis_id(source)
    table, receipt = out_dir / f"{name}.h.tsv.gz", out_dir / f"{name}.conversion.json"
    try:
        _refuse_what_would_be_lost(source)
    except SharedVariantError:
        receipt.unlink(missing_ok=True)  # one of an earlier version, which did not check
        raise
    source_sha256 = sha256_file(source)
    expected = {
        "source_file": str(source), "source_sha256": source_sha256, "shared_variants_sha256": shared.sha256,
        "converter_version": shared.lift["converter_version"],
        "tools": f"{shared.lift['tools']}; shared_variants {VERSION}",
        **{key: shared.lift[key] for key in ("grch37_sha256", "grch38_sha256", "chain_sha256")},
        "analysis_id": name, "output_file": str(table), "rows_read": shared.oriented["rows_read"],
        "rows_written": shared.rows, "rows_lost": shared.oriented["rows_read"] - shared.rows,
        "lost_by_reason": shared.lost,
        "panel_frequency": {key: shared.fill[key] for key in ("panel_id", "panel_sha256")},
    }
    if receipt.is_file() and table.is_file():
        record = json.loads(receipt.read_text(encoding="utf-8"))
        if (all(record.get(key) == value for key, value in expected.items())
                and record.get("output_bytes") == table.stat().st_size and record.get("output_sha256") == sha256_file(table)):
            return {**record, "skipped": True}
    receipt.unlink(missing_ok=True)
    own = read_columns(source, (*VARIANT, *VALUES))
    for column in VARIANT:
        if not own[column].equals(shared.variants[column]):
            raise SharedVariantError(f"{source}: its {column} column is not {shared.oriented['source_file']}'s")
    values = {column: own[column].take(shared.source_row) for column in VALUES}
    values["beta"] = turned(values["beta"], shared.turned)
    lifted = pa.table({name: values.get(name, shared.cells.get(name)) for name in shared.header})
    csv = _csv()
    descriptor, partial = tempfile.mkstemp(prefix=f".{name}.", dir=out_dir)
    os.close(descriptor)
    try:
        with open(partial, "wb") as raw, gzip.GzipFile("", "wb", compresslevel=1, fileobj=raw, mtime=0) as packed:
            packed.write(("\t".join(shared.header) + "\n").encode())
            csv.write_csv(lifted, pa.PythonFile(packed, mode="w"), csv.WriteOptions(
                include_header=False, delimiter="\t", quoting_style="none", batch_size=1 << 16))
        record = {
            **expected, "output_sha256": sha256_file(Path(partial)), "output_bytes": os.stat(partial).st_size,
        }
        os.chmod(partial, 0o644)
        os.replace(partial, table)
        # The receipt last: a table without one is redone, never trusted.
        atomic_write(receipt, json.dumps(record, indent=2) + "\n")
    finally:
        Path(partial).unlink(missing_ok=True)
    return record


_shared: Shared | None = None


def _apply(task: tuple[Path, Path]) -> tuple[Path, str]:
    try:
        return task[0], "skipped" if apply_file(*task, _shared).get("skipped") else "written"
    except (InventoryError, OSError, ValueError) as exc:
        return task[0], f"FAILED: {exc}"


def apply_all(sources: Sequence[Path], directory: Path, out_dir: Path, *, jobs: int = 1) -> int:
    """Lift every file; return how many failed."""
    global _shared
    _shared = Shared(directory)
    out_dir.mkdir(parents=True, exist_ok=True)
    names = Counter(analysis_id(source) for source in sources)
    repeated = [name for name, count in names.items() if count > 1]
    if repeated:
        raise SharedVariantError(f"two files would be written as one: {', '.join(sorted(repeated)[:10])}")
    failed = 0
    # Forked, so that every worker reads the one copy of the list.
    with get_context("fork").Pool(min(jobs, len(sources)), maxtasksperchild=20) as pool:
        for done, (source, outcome) in enumerate(
            pool.imap_unordered(_apply, [(source, out_dir) for source in sources]), start=1
        ):
            failed += outcome.startswith("FAILED")
            print(f"[{done}/{len(sources)}] {analysis_id(source)}: {outcome}", flush=True)
    return failed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    first = commands.add_parser("orient", help="work out each variant's reference allele, from one file")
    first.add_argument("--source", required=True, type=Path)
    first.add_argument("--out-dir", required=True, type=Path)
    first.add_argument("--grch37", required=True, type=Path, help="indexed FASTA, contigs 1-22, X, Y")
    first.add_argument("--byte-genome", required=True, type=Path)
    first.add_argument("--chain", required=True, type=Path)
    first.add_argument("--common-variants", required=True, type=Path, help="a gzipped CPRA Variant Reference")
    first.add_argument("--panel", required=True, type=Path, help="an LD panel's ancestry directory")
    first.add_argument("--workers", type=int, default=1)
    last = commands.add_parser("apply", help="put each file's effects on the lifted variants")
    last.add_argument("sources", nargs="+", type=Path)
    last.add_argument("--shared", required=True, type=Path, help="orient's --out-dir, with lifted/ and filled/")
    last.add_argument("--out-dir", required=True, type=Path)
    last.add_argument("--jobs", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        if args.command == "orient":
            resources = Resources(args.grch37, args.byte_genome, args.chain, args.common_variants, args.panel)
            print(json.dumps(orient(args.source, args.out_dir, resources, workers=args.workers), indent=2))
            return 0
        failed = apply_all(args.sources, args.shared, args.out_dir, jobs=args.jobs)
    except (InventoryError, subprocess.SubprocessError) as exc:
        print(exc, file=sys.stderr)
        return 1
    if failed:
        print(f"{failed} of {len(args.sources)} files failed", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
