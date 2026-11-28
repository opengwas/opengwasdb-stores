#!/usr/bin/env python3
"""Construct one matrix-free LD-panel block from diploid genotype dosages.

The public API is :func:`construct_block`.  Genotypes are individuals by
variants with values 0/1/2 (NaN is mean-imputed).  The function deliberately
does not own acquisition: callers may pass an in-memory array or use the CLI,
which asks plink2 to extract one interval from a pfile/bfile.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

from scratch import scratch_dir

# Block-level process parallelism is the only parallel layer. Prevent each
# scipy eigensolver from creating another large BLAS thread pool.
for _thread_var in (
    "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "BLIS_NUM_THREADS",
):
    os.environ.setdefault(_thread_var, "1")

import numpy as np
import scipy.linalg

from opengwasdb.variants.normalise import VariantNormalisationError, normalise_chromosome
from opengwasdb.variants.ploidy import MALE_X_CODING, Zone, span_zone, zones


@dataclass(frozen=True)
class BlockResult:
    variant_table: list[dict[str, object]]
    eigenvalues: np.ndarray
    eigenvectors: np.ndarray
    provenance: dict[str, object]


def chromosome_label(chrom: object) -> str:
    """The canonical chromosome label: ``chrM`` is ``MT``, ``chrX`` is ``X`` (ADR 0052). A label
    the engine cannot place keeps its old spelling (``chr`` stripped), as the autosomes' did."""
    try:
        return str(normalise_chromosome(str(chrom)))
    except VariantNormalisationError:
        return str(chrom).removeprefix("chr")


def canonical_alid(chrom: object, pos: object, allele1: str, allele2: str) -> str:
    """Return the store ALID, with the two uppercase alleles sorted."""
    chrom = chromosome_label(chrom)
    a1, a2 = sorted((allele1.upper(), allele2.upper()))
    if not chrom or int(pos) < 1 or not a1 or not a2 or a1 == a2:
        raise ValueError("invalid chromosome, position, or alleles")
    return f"{chrom}:{int(pos)}:{a1}:{a2}"


def variant_alids(variants: list[dict[str, object]]) -> list[str | None]:
    """Each variant's ALID, or None for a record no ALID can name."""
    alids: list[str | None] = []
    for v in variants:
        try: alids.append(canonical_alid(v["chrom"], v["pos"], str(v["allele1"]), str(v["allele2"])))
        except ValueError: alids.append(None)
    return alids


def counted_alleles(variants: list[dict[str, object]]) -> list[str]:
    """Which allele each column's dosage counts, uppercased.

    PLINK's additive export names it in the column header (``<ID>_<allele>``),
    and :func:`plink_export_variants` records it as ``counted``. This plink2
    counts REF, not ALT, so assuming ALT is what inverted every shipped panel's
    EAF (#348). Every caller therefore states it: there is no default, because
    a default is how the wrong allele got read in the first place.
    """
    counted: list[str] = []
    for v in variants:
        alleles = (str(v["allele1"]).upper(), str(v["allele2"]).upper())
        if "counted" not in v:
            raise ValueError(f"variant {v.get('chrom')}:{v.get('pos')} does not name the allele "
                             "its dosage counts; pass 'counted' explicitly")
        allele = str(v["counted"]).upper()
        if allele not in alleles:
            raise ValueError(f"counted allele {allele!r} is neither {alleles[0]} nor {alleles[1]}")
        counted.append(allele)
    return counted


#: A kept sample's `SEX` in plink's coding.
MALE, FEMALE = 1, 2
#: Labels that name a PAR rather than a chromosome: a PAR variant is kept on X (ADR 0109, D3).
PAR_LABELS = ("XY", "PAR1", "PAR2")


def psam_sexes(psam: Path, ids: list[str]) -> list[int]:
    """Each id's plink ``SEX`` (1 male, 2 female, 0 unknown) from a psam, in the order of ``ids``;
    0 for an id the psam does not hold or a psam without a SEX column."""
    with psam.open(newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        header = [h.lstrip("#") for h in next(reader)]
        if "SEX" not in header:
            return [0] * len(ids)
        iid, sex = header.index("IID"), header.index("SEX")
        found = {row[iid]: row[sex] for row in reader if len(row) > max(iid, sex)}
    return [int(found[i]) if found.get(i) in ("1", "2") else 0 for i in ids]


def block_ploidy(variants: list[dict[str, object]], sexes: list[int] | None,
                 n: int) -> tuple[dict[str, object] | None, np.ndarray | None]:
    """The block's ploidy record and each individual's weight in allele copies.

    ``None`` weights mean everyone has two copies (the autosomes, X's PARs). Outside them a
    sample with one copy (a male on X outside the PARs, anyone on MT, a male on Y) weighs 1/2,
    because its dosage is 0 or 2 (``MALE_X_CODING``) while it carries one allele
    (``opengwasdb.ld.build.alleles``). A block across a PAR boundary, or one that mixes
    chromosomes, is refused: it would mix two ploidy models (ADR 0109).
    """
    labels = {chromosome_label(v["chrom"]) for v in variants}
    if len(labels) > 1:
        raise ValueError(f"a block lies on one chromosome, not {sorted(labels)}")
    chrom = labels.pop() if labels else ""
    if chrom in PAR_LABELS:
        raise ValueError(f"chromosome {chrom!r} names a pseudoautosomal region: PAR variants are kept "
                         "on X with their X positions (ADR 0109); convert X without --split-par")
    if chrom not in ("X", "Y", "MT"):
        return None, None
    positions = np.array([int(v["pos"]) for v in variants], dtype=np.int64)
    span_zone(chrom, int(positions.min()), int(positions.max()))     # refuses a PAR boundary crossing
    found = {int(z) for z in zones(chrom, positions)}
    if len(found) > 1:
        raise ValueError(f"{chrom} variants lie in more than one ploidy zone: a block must not cross "
                         "a pseudoautosomal boundary (ADR 0109)")
    zone = Zone(found.pop())
    record: dict[str, object] = {"chromosome": chrom, "zone": zone.name}
    if sexes is not None and len(sexes) != n:
        raise ValueError("sexes length does not match genotypes")
    if zone is Zone.DIPLOID:
        return record, None
    if zone is Zone.MT:
        one = np.ones(n, dtype=bool)
    else:
        if sexes is None or not all(s in (MALE, FEMALE) for s in sexes):
            raise ValueError(f"chromosome {chrom} outside the PARs needs every individual's sex "
                             "(1 male, 2 female): a male's copies differ from a female's (ADR 0109)")
        male = np.array([s == MALE for s in sexes])
        if zone is Zone.Y_MALE and not male.all():
            raise ValueError(f"chromosome Y is built from males only, and {int((~male).sum())} individual(s) "
                             "are female: build Y from the panel's males-only keep file (ADR 0109)")
        one = male
        record.update(n_males=int(male.sum()), n_females=int((~male).sum()))
    if zone is Zone.X_HEMIZYGOUS:
        record["male_x_coding"] = MALE_X_CODING
    return record, np.where(one, 0.5, 1.0)


def refuse_heterozygous_one_copy(g: np.ndarray, weights: np.ndarray, variants: list[dict[str, object]]) -> None:
    """A one-copy individual's dosage is 0 or 2; any other is an input error, not a genotype to count."""
    calls = g[weights < 1.0]
    bad = ~np.isnan(calls) & (calls != 0) & (calls != 2)
    if bad.any():
        column = int(np.flatnonzero(bad.any(axis=0))[0])
        raise ValueError(f"{int(bad.sum())} call(s) of a one-copy individual (a male outside the PARs, or "
                         f"haploid Y or MT) are not 0 or 2, first at {variants[column]['chrom']}:"
                         f"{variants[column]['pos']}: a haploid call is homozygous (ADR 0109)")


def allele_copies(g: np.ndarray, weights: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Each column's counted-allele copies and allele total over the called individuals, weighting
    a one-copy individual 1/2 (its dosage is 0 or 2 and it carries one allele)."""
    w = weights[:, None]
    return np.nansum(g * w, axis=0), 2.0 * ((~np.isnan(g)) * w).sum(axis=0)


def standardised_ea_dosages(genotypes: np.ndarray, variants: list[dict[str, object]],
                            rows: list[dict[str, object]], *,
                            sexes: list[int] | None = None) -> tuple[np.ndarray, np.ndarray]:
    """Unit-norm centred effect-allele dosages for panel ``rows``, and their EAF.

    ``genotypes`` and ``variants`` are as :func:`construct_block` takes them;
    each row names its effect allele by ``EA``, and its source record by
    ``BP``/``REF``/``ALT`` or, in tables that predate them, by ``SNP``. An ALID
    can name two records (#348), so a row that names more than one is refused.
    A column's dosage counts the allele the export names, which
    :func:`counted_alleles` reads: this plink2 counts REF, so a dosage read as
    ALT would give the other allele's EAF (#348). Missing calls are
    mean-imputed, as in construction, so for a block built from these genotypes
    ``x.T @ x`` is the LD its eigendecomposition stores. On X outside the PARs, Y and MT the EAF
    counts allele copies (``block_ploidy``), which needs ``sexes`` on X and Y.
    """
    _, weights = block_ploidy(variants, sexes, len(genotypes))
    if all("REF" in r and "ALT" in r for r in rows):
        keys = [(int(v["pos"]), str(v["allele1"]).upper(), str(v["allele2"]).upper()) for v in variants]
        wanted = [(int(r["BP"]), str(r["REF"]), str(r["ALT"])) for r in rows]
    else:
        keys, wanted = variant_alids(variants), [str(r["SNP"]) for r in rows]
    records = Counter(k for k in keys if k is not None)
    ambiguous = [w for w in wanted if records[w] > 1]
    if ambiguous: raise ValueError(f"{len(ambiguous)} rows name more than one source record, e.g. {ambiguous[0]}")
    index = {k: i for i, k in enumerate(keys) if k is not None}
    columns = [index[w] for w in wanted]
    counted = counted_alleles(variants)
    raw = np.asarray(genotypes, dtype=np.float64)[:, columns]
    counted_is_ea = np.array([counted[c] == str(r["EA"]).upper() for c, r in zip(columns, rows)])
    dosage = np.where(counted_is_ea, raw, 2 - raw)
    means = np.nanmean(dosage, axis=0)
    x = np.where(np.isnan(dosage), means, dosage) - means
    if weights is None:
        return x / np.sqrt((x * x).sum(axis=0)), means / 2
    alt, total = allele_copies(np.asarray(genotypes, dtype=np.float64)[:, columns], weights)
    freq = alt / total
    return x / np.sqrt((x * x).sum(axis=0)), np.where(counted_is_ea, freq, 1 - freq)


def construct_block(
    genotypes: np.ndarray,
    variants: list[dict[str, object]],
    *,
    individual_ids: list[str] | None = None,
    interval: str = "unknown",
    mac_threshold: int = 50,
    maf_threshold: float | None = None,
    max_missing_rate: float | None = None,
    cumulative_variance_target: float = 0.99,
    component_floor: int = 250,
    sexes: list[int] | None = None,
) -> BlockResult:
    """Filter by one variant floor and return a stable eigendecomposition and provenance.

    The floor is ``maf_threshold`` when given, else ``mac_threshold``; a MAF
    floor replaces the MAC floor rather than adding to it (#241). MAF is the
    minor-allele count over twice the called individuals, so missing calls do
    not dilute it. ``max_missing_rate``, when given, drops variants with a
    larger share of individuals uncalled.

    ``sexes`` is each individual's plink ``SEX`` (1 male, 2 female). On X outside the PARs, Y and
    MT an individual has one copy and is coded 0/2 (owner ruling D1, ADR 0109), so EAF and MAC
    count allele copies, not twice the individuals: a male outside X's PARs weighs 1/2, Y is built
    from males, and MT is haploid in everyone. X outside the PARs and Y need every ``sexes``. The
    autosomes and X's PARs are diploid and count as they always did.
    """
    g = np.asarray(genotypes, dtype=np.float64)
    if g.ndim != 2 or g.shape[1] != len(variants):
        raise ValueError("genotypes must be individuals x variants")
    if individual_ids is not None and len(individual_ids) != g.shape[0]:
        raise ValueError("individual_ids length does not match genotypes")
    if (not 0 < cumulative_variance_target <= 1 or mac_threshold < 0 or component_floor < 0
            or (maf_threshold is not None and not 0 <= maf_threshold <= .5)
            or (max_missing_rate is not None and not 0 <= max_missing_rate <= 1)):
        raise ValueError("invalid construction threshold")
    if g.shape[0] < 2:
        raise ValueError("at least two individuals are required")
    ploidy, weights = block_ploidy(variants, sexes, g.shape[0])
    if weights is not None: refuse_heterozygous_one_copy(g, weights, variants)

    # Mean-impute missing calls before centring.  All-missing variants become
    # non-finite and are excluded along with invariant variants.
    ac = np.nansum(g, axis=0)
    called = np.sum(~np.isnan(g), axis=0)
    means = np.divide(ac, called, out=np.full(g.shape[1], np.nan), where=called > 0)
    filled = np.where(np.isnan(g), means, g)
    if weights is None:
        copies_alt, copies_total = ac, 2 * called
    else:
        copies_alt, copies_total = allele_copies(g, weights)
    mac = np.minimum(copies_alt, copies_total - copies_alt)
    maf = np.divide(mac, copies_total, out=np.zeros(g.shape[1]), where=called > 0)
    all_missing = called == 0
    invariant = ~all_missing & (mac == 0)
    polymorphic = ~all_missing & ~invariant
    above = maf >= maf_threshold if maf_threshold is not None else mac >= mac_threshold
    below = polymorphic & ~above
    missing_rate = (g.shape[0] - called) / g.shape[0]
    high_missing = polymorphic & above & (missing_rate > max_missing_rate if max_missing_rate is not None
                                          else np.zeros(g.shape[1], dtype=bool))
    eligible = polymorphic & above & ~high_missing
    # Polymorphic yet constant once mean-imputed (every called individual
    # heterozygous): nothing to correlate. Decided before collisions, as its
    # MAF of 0.5 would otherwise win one.
    constant = np.zeros(g.shape[1], dtype=bool)
    if eligible.any():
        candidates = g[:, eligible]
        constant[eligible] = np.nanmax(candidates, axis=0) == np.nanmin(candidates, axis=0)
    zero_variance = eligible & constant
    eligible &= ~constant
    # A record no ALID can name, or one repeated verbatim, cannot be read back
    # by any consumer, so it is excluded and counted rather than kept.
    alids = variant_alids(variants)
    unnameable = eligible & np.array([a is None for a in alids], dtype=bool)
    keys = [(int(v["pos"]), str(v["allele1"]).upper(), str(v["allele2"]).upper()) for v in variants]
    repeats = Counter(keys)
    duplicate_record = eligible & ~unnameable & np.array([repeats[k] > 1 for k in keys], dtype=bool)
    eligible &= ~unnameable & ~duplicate_record
    # An ALID naming two source records is ambiguous to every consumer: gnomAD
    # splits multi-allelic sites, so the deletion GA>G and the insertion G>GA
    # at one position both become pos:G:GA (#241, #348). Of the eligible
    # records sharing an ALID, keep the one with the higher MAF, then the
    # higher call rate, then the earlier input record: the record a GWAS
    # reporting that ALID most likely means, and a well-called one where two
    # tie on MAF. `repair_panel` settles such a tie on row order instead,
    # because a shipped block table records no call rate.
    best: dict[str, int] = {}
    for i in np.flatnonzero(eligible):
        alid = alids[i]
        j = best.get(alid)
        if j is None or (maf[i], -missing_rate[i]) > (maf[j], -missing_rate[j]): best[alid] = int(i)
    winners = set(best.values())
    collided = np.array([bool(eligible[i]) and i not in winners for i in range(len(alids))], dtype=bool)
    kept = np.flatnonzero(eligible & ~collided)
    if not len(kept):
        raise ValueError("no variants remain after variant-floor/invariant filtering")

    x = filled[:, kept]
    x -= x.mean(axis=0)
    scale = np.sqrt(np.sum(x * x, axis=0))
    nonzero = scale > 0  # constant columns were excluded above; this is the numerical backstop
    zero_variance = int(zero_variance.sum()) + int((~nonzero).sum())
    kept = kept[nonzero]
    x = x[:, nonzero] / scale[nonzero]
    # A column's dosage counts whichever allele the export's header names, and
    # this plink2 counts REF (#348), while panel rows declare the
    # lexicographically canonical effect allele. Reverse the centred dosage
    # where the canonical EA is not the counted allele, so eigenvector rows and
    # reported alleles agree.
    counted = counted_alleles(variants)
    orientation = np.array([
        1.0 if counted[int(i)] == min(str(variants[int(i)]["allele1"]).upper(),
                                      str(variants[int(i)]["allele2"]).upper()) else -1.0
        for i in kept
    ])
    x *= orientation
    # x.T @ x can be enormous while its rank is bounded by the sample count.
    # A thin SVD gives the same nonzero eigenpairs without allocating the
    # variant-by-variant LD matrix: x.T @ x = V diag(s**2) V.T.
    _, singular_values, vt = scipy.linalg.svd(
        x, full_matrices=False, check_finite=False, lapack_driver="gesdd"
    )
    vals = singular_values * singular_values
    vecs = vt.T
    positive = np.maximum(vals, 0.0)
    total = float(positive.sum()) or 1.0
    target_k = int(np.searchsorted(np.cumsum(positive) / total, cumulative_variance_target)) + 1
    k = min(max(target_k, component_floor), len(vals))
    achieved = float(np.cumsum(positive)[k - 1] / total)

    table: list[dict[str, object]] = []
    for source_i in kept:
        v = variants[int(source_i)]
        a1, a2 = sorted((str(v["allele1"]).upper(), str(v["allele2"]).upper()))
        # EAF is for canonical A1, whose frequency follows from the allele the
        # column counts (#348).
        counted_freq = (float(means[source_i] / 2) if weights is None
                        else float(copies_alt[source_i] / copies_total[source_i]))
        eaf = counted_freq if a1 == counted[source_i] else 1 - counted_freq
        table.append({
            "CHR": chromosome_label(v["chrom"]), "BP": int(v["pos"]),
            "SNP": canonical_alid(v["chrom"], v["pos"], a1, a2),
            "OA": a2, "EA": a1, "EAF": eaf, "MAC": float(mac[source_i]),
            # The source record, which an ALID alone cannot name (#348).
            "REF": str(v["allele1"]).upper(), "ALT": str(v["allele2"]).upper(),
        })
    provenance = {
        "interval": interval, "n_individuals": int(g.shape[0]),
        "n_variants_input": int(g.shape[1]), "n_variants_retained": len(table),
        "mac_threshold": None if maf_threshold is not None else mac_threshold,
        "maf_threshold": maf_threshold, "max_missing_rate": max_missing_rate,
        "alid_collision_rule": "keep_highest_maf",
        "n_variants_all_missing": int(all_missing.sum()), "n_variants_invariant": int(invariant.sum()),
        "n_variants_below_floor": int(below.sum()), "n_variants_high_missing": int(high_missing.sum()),
        "n_variants_zero_variance": zero_variance, "n_variants_unnameable": int(unnameable.sum()),
        "n_variants_duplicate_record": int(duplicate_record.sum()),
        "n_variants_alid_collision": int(collided.sum()),
        "below_floor_mac_counts": {str(int(m)): int(c) for m, c in zip(*np.unique(mac[below], return_counts=True))},
        "missing_call_rate": float(missing_rate.mean()),
        "max_missing_call_rate_retained": float(missing_rate[kept].max()),
        "retained_missing_call_rate_over": {str(c): int((missing_rate[kept] > c).sum()) for c in (.05, .1, .5)},
        "cumulative_variance_target": cumulative_variance_target,
        "component_floor": component_floor, "components_retained": k,
        "achieved_variance": achieved,
    }
    if ploidy is not None: provenance["ploidy"] = ploidy
    return BlockResult(table, vals, vecs[:, :k], provenance)


def _atomic_outputs(base: Path, result: BlockResult) -> None:
    base.parent.mkdir(parents=True, exist_ok=True)
    token = next(tempfile._get_candidate_names())
    table_tmp = base.with_name(f".{base.name}.{token}.tsv")
    eig_tmp = base.with_name(f".{base.name}.{token}.ldeig.npz")
    prov_tmp = base.with_name(f".{base.name}.{token}.provenance.json")
    try:
        with table_tmp.open("w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(result.variant_table[0]), delimiter="\t")
            writer.writeheader(); writer.writerows(result.variant_table)
        with eig_tmp.open("wb") as fh:
            np.savez_compressed(fh, values=result.eigenvalues, vectors=result.eigenvectors)
        prov_tmp.write_text(json.dumps(result.provenance, indent=2, sort_keys=True) + "\n")
        table_tmp.replace(base.with_suffix(".tsv"))
        eig_tmp.replace(base.with_suffix(".ldeig.npz"))
        # Provenance is the completion marker and is therefore renamed last.
        prov_tmp.replace(base.with_suffix(".provenance.json"))
    finally:
        for path in (table_tmp, eig_tmp, prov_tmp): path.unlink(missing_ok=True)


def plink_source_args(pfile: Path | None, bfile: Path | None) -> list[str]:
    if pfile is not None:
        result = ["--pfile", str(pfile)]
        if Path(str(pfile) + ".pvar.zst").exists(): result.append("vzs")
        return result
    if bfile is not None: return ["--bfile", str(bfile)]
    raise ValueError("a pfile or bfile is required")


def read_plink_raw(path: Path) -> tuple[np.ndarray, list[str], list[str]]:
    """Read PLINK's additive export without dtype-inferencing metadata fields."""
    with path.open(newline="") as fh:
        reader = csv.reader(fh, delimiter="\t")
        try:
            header = next(reader)
        except StopIteration as exc:
            raise ValueError(f"empty PLINK raw export: {path}") from exc
        if len(header) < 7 or header[1] != "IID":
            raise ValueError(f"unexpected PLINK raw header: {path}")
        names = header[6:]
        ids: list[str] = []
        rows: list[list[float]] = []
        for line_number, fields in enumerate(reader, start=2):
            if len(fields) != len(header):
                raise ValueError(f"malformed PLINK raw row {line_number}: {path}")
            ids.append(fields[1])
            rows.append([np.nan if value in {"NA", ".", ""} else float(value)
                         for value in fields[6:]])
    return np.asarray(rows, dtype=np.float64), names, ids


def plink_export_variants(pvar: Path, names: list[str]) -> list[dict[str, object]]:
    """The variants a PLINK additive export holds, in its column order.

    Each raw column must be named ``<ID>_<counted allele>``, and that name is the
    only record of which allele the dosage counts: this plink2's ``--export A``
    counts REF, not ALT, which an earlier revision of this module assumed and
    which inverted every shipped panel's EAF (#348). A column without a suffix,
    with an empty one, or with one naming neither of its record's alleles is a
    malformed export, and the build stops rather than reading an allele nobody
    stated.
    """
    records: dict[str, tuple[str, str, str, str]] = {}
    with pvar.open() as fh:
        for line in fh:
            if line.startswith("##"): continue
            fields = line.rstrip("\n").split("\t")
            if fields[0].lstrip("#") == "CHROM": continue
            chrom, pos, vid, ref, alt = fields[:5]
            records.setdefault(vid, (chrom, pos, ref, alt))
    variants: list[dict[str, object]] = []
    for name in names:
        vid, separator, counted = name.rpartition("_")
        if not (separator and counted):
            raise ValueError(f"PLINK export column {name!r} does not name the allele it counts")
        if vid not in records:
            raise ValueError(f"PLINK export column {name!r} names no variant in {pvar}")
        chrom, pos, ref, alt = records[vid]
        if counted.upper() not in (ref.upper(), alt.upper()):
            raise ValueError(f"PLINK export column {name!r} counts {counted}, not an allele of {vid}")
        variants.append({"chrom": chrom, "pos": pos, "allele1": ref, "allele2": alt,
                         "counted": counted.upper()})
    return variants


def _plink_extract(args: argparse.Namespace, work: Path) -> tuple[np.ndarray, list[dict[str, object]], list[str]]:
    prefix = work / "block"
    cmd = [args.plink2, *plink_source_args(args.pfile, args.bfile), "--chr", str(args.chrom),
           "--from-bp", str(args.start), "--to-bp", str(args.end),
           "--keep", str(args.keep), "--make-pgen", "--out", str(prefix)]
    subprocess.run(cmd, check=True)
    subprocess.run([args.plink2, "--pfile", str(prefix), "--export", "A", "--out", str(prefix)], check=True)
    genotypes, names, ids = read_plink_raw(prefix.with_suffix(".raw"))
    return genotypes, plink_export_variants(prefix.with_suffix(".pvar"), names), ids


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--pfile", type=Path); src.add_argument("--bfile", type=Path)
    ap.add_argument("--keep", type=Path, required=True); ap.add_argument("--chrom", required=True)
    ap.add_argument("--start", type=int, required=True); ap.add_argument("--end", type=int, required=True)
    ap.add_argument("--out", type=Path, required=True)
    floor = ap.add_mutually_exclusive_group()
    floor.add_argument("--mac", type=int, default=50)
    floor.add_argument("--maf", type=float, help="MAF floor over called individuals; replaces --mac")
    ap.add_argument("--max-missing", type=float, help="Drop variants with a larger share of individuals uncalled")
    ap.add_argument("--cumvar", type=float, default=.99); ap.add_argument("--min-k", type=int, default=250)
    ap.add_argument("--plink2", default="plink2")
    args = ap.parse_args()
    # The requested interval must lie in one ploidy zone, whatever variants it holds (ADR 0109).
    label = chromosome_label(args.chrom)
    if label in ("X", "Y"): span_zone(label, args.start, args.end)
    with scratch_dir("ld-block-") as tmp:
        g, variants, ids = _plink_extract(args, Path(tmp))
        # The psam of the extracted fileset carries SEX where conversion was given --update-sex.
        sexes = psam_sexes(Path(tmp) / "block.psam", ids) if label in ("X", "Y") else None
        result = construct_block(g, variants, individual_ids=ids, sexes=sexes,
            interval=f"{args.chrom}:{args.start}-{args.end}", mac_threshold=args.mac,
            maf_threshold=args.maf, max_missing_rate=args.max_missing,
            cumulative_variance_target=args.cumvar, component_floor=args.min_k)
    _atomic_outputs(args.out, result)
    return 0


if __name__ == "__main__": raise SystemExit(main())
