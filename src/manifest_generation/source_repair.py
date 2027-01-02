"""Repair a reviewed GWAS-SSF fault in a new copy, leaving the source untouched.

The reviewed table has exactly ``analysis_id``, ``source_file``, ``repair``,
``n_cases``, ``n_controls``, ``source`` and ``reason``. One row makes one
``<analysis_id>.h.tsv.gz`` and one ``<analysis_id>.repair.json``. The JSON record
holds both checksums, the review evidence and an account of every row.

**A cell means what the engine's GWAS-SSF reader takes it to mean.** Spaces around
a number are trimmed; ``""``, ``.``, ``NA``, ``NaN``, ``nan`` and ``None`` are
missing; anything else is a number only when ``float`` reads it as a finite one.
The effect is ``beta`` (or ``BETA``), else the row's ``odds_ratio``; the SE is a
positive ``standard_error``, else a 95% interval that encloses the effect, else
one derived from beta and P. A repair never takes away a precision the engine
could use: an SE is blanked for P only where the engine then derives a positive,
finite one, and a row the engine cannot use before the repair (no effect, or no
precision of any kind) is kept as it is and counted. Where the engine would read
a line in a way this tool does not follow -- a quote, which it unquotes; a control or non-ASCII byte
in a number; a carriage return inside a line; a row with the wrong number of
cells -- the file is refused rather than repaired on a guess.

**How it runs.** The parent reads the source once, checksumming the compressed
bytes as it decompresses them, and cuts the text into bands of whole lines. A
pool of processes transforms each band with numpy and compresses it as a gzip
member of its own; the parent writes the members in order, so memory is bounded
by the bands in flight. Several files are each read by a process of their own,
with their own share of the band workers: reading files in threads of one
process serialises them on its GIL (8 of OGS-00032's files took 242 s in
threads, 22 s in processes). Only the cells a repair changes are rewritten: every
other byte, line endings included, is the source's.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import fcntl
import gzip
import hashlib
import json
import math
import re
import multiprocessing
import os
import multiprocessing.connection
import shutil
import signal
import sys
import tempfile
import threading
import time
import zlib
from collections import deque
from concurrent.futures import Executor, Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from multiprocessing.connection import Connection
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, Sequence

import numpy as np
from scipy.special import ndtri

from ogstores.bundle import COUNTED_REPAIRS

REPAIR_TOOL_VERSION = "8"
REPAIRS = {
    "se_from_p": "rounded_se",
    "se_from_p_single_cohort": "single_cohort_firth_p_with_wald_se",
    "per_genotype_sd": "per_genotype_sd",
    "linear_0_1": "linear_0_1",
    "neff_z_to_log_or": "effect_written_as_z_over_sqrt_2pq_neff",
    "per_genotype_sd_standardised": "per_genotype_sd_and_standardised_phenotype",
    "per_genotype_sd_lmor": "per_genotype_sd_through_lmor",
    "reverse_effects": "effects_for_the_other_allele",
    "reverse_common_allele": "effects_for_the_minor_allele",
    "reverse_swapped_z": "z_kept_its_sign_when_alleles_were_swapped",
    "beta_in_odds_ratio": "beta_in_the_odds_ratio_column",
    "blank_chromosome_x": "effects_misfiled_on_chromosome_x",
    "z_to_beta": "effect_is_a_z_score",
    "or_to_log_or": "odds_ratio_written_as_beta",
    "inverse_se": "one_over_se_written_as_se",
}
#: Repairs that turn an effect round, for the allele the row states (#640, #652). They change
#: a beta's or z-score's sign, or invert an odds ratio, and nothing else; the SE and P stand.
REVERSALS = ("reverse_effects", "reverse_common_allele", "reverse_swapped_z")
SE_FROM_P = ("se_from_p", "se_from_p_single_cohort")
#: The earlier tool versions whose copies a repeat run takes as this version's, by repair (#643).
#: Version 6 added ``z_to_beta`` and ``or_to_log_or`` and changed no other repair's rows, so a
#: version 5 copy of the eleven others stands; a reversal's rows are the same at every version
#: (#653). Version 7 changed only ``se_from_p``'s rows, and only those with a beta within
#: `NEAR_ZERO_EFFECT` of 0 or a derived SE that is not finite and positive as a float32: an earlier
#: copy of it stands only if this version writes the same text (`version_stands`); its compression
#: may differ. Every other check of the receipt still applies, and its recorded version is kept.
#: ``inverse_se`` came within version 7 (#647), and version 8 holds it to stricter checks and keeps
#: an interval of the corrected SE: a version 7 copy stands only if it passes those checks and has the
#: text this version writes. Version 8 changed no other repair's rows.
EARLIER_VERSIONS: dict[str, tuple[str, ...]] = {
    repair: ("5", "6", "7") for repair in REPAIRS
} | {"z_to_beta": ("6", "7"), "or_to_log_or": ("6", "7"), "inverse_se": ("7",)}
#: The smallest normal double. A source that rounds a beta to 0 may write it as +-this (DBL_MIN, the
#: sentinel `candidate_workflow.read_effect_placeholder_exclusions` describes): ``se_from_p`` takes
#: it for 0, because its |beta| / z(P), about 1e-308, is 0 in the Store's dtype (#643).
NEAR_ZERO_EFFECT = float(np.finfo(np.float64).tiny)
#: A number in E notation with an exponent of -38 or less, or +16 or more. Every beta whose SE
#: version 7 keeps and version 6 blanked is one: |beta| <= `NEAR_ZERO_EFFECT`, or |beta| / z(P) not
#: finite and positive as a float32. That needs |beta| below about 2.7e-44 (z(P) is at most 38.5
#: for a P above 0, and a float32 below 7e-46 is 0), written down to a mantissa of 0.000001, or
#: above about 4.8e22 (z(P) is at least 1.4e-16 for a P below 1). A tiny P matches too, and then
#: costs only a trial copy. A beta written in fixed notation with 38 or more zeros is not matched.
_EXTREME_NUMBER = re.compile(
    rb"[eE](?:-0*(?:3[89]|[4-9][0-9]|[1-9][0-9]{2,})|\+?0*(?:1[6-9]|[2-9][0-9]|[1-9][0-9]{2,}))")


def version_stands(repair: str, version: object, same_text: Callable[[], bool] | None = None) -> bool:
    """Whether a copy that `version` of this tool made by `repair` is this version's copy.

    A ``se_from_p`` copy from before version 7, and an ``inverse_se`` copy of version 7, stand only
    if ``same_text()`` says this version writes the same text (`_earlier_copy_unchanged`).
    """
    if version == REPAIR_TOOL_VERSION or repair in REVERSALS:
        return True
    if version not in EARLIER_VERSIONS.get(repair, ()):
        return False
    if repair not in SE_FROM_P and repair != "inverse_se" or (repair in SE_FROM_P and version == "7"):
        return True
    return same_text is not None and same_text()


#: ``beta_in_odds_ratio`` renames the column. The GWAS Catalog's harmonisation took the values for
#: ratios, so where it swapped the alleles it inverted them: there the beta for the stated allele is
#: -1/value. Two things must show the values are betas (#640): some are negative, which no ratio is,
#: and |beta/SE| is the P-value's |z| to within the tolerance on all but this share of rows.
#: ``inverse_se`` is held to the same tolerance and share, with the SE it writes (#647).
BETA_Z_TOLERANCE = 0.05
BETA_Z_MAX_SHARE = 0.01
#: The least share of the rows ``inverse_se`` rewrites whose P must tell 1/SE from the SE written: their
#: two |z| are over twice the tolerance apart. A file whose SEs are all near 1, or betas near 0, has none.
INVERSE_SE_MIN_COMPARED = 0.5
#: The largest SE the Store holds (format 0.2.3, docs/runtime.md): it leaves out an association above it.
LARGEST_STORED_SE = 65504.0
#: A P of 0, or too small to trust its z: |z| is at least this one's.
SMALLEST_P = 1e-300
#: How far each bound may be from 1.96 corrected SEs off beta, as a share of that distance, and still be theirs.
INTERVAL_TOLERANCE = 0.05
#: Repairs whose factor or guard reads the reviewed case and control counts: the copies'
#: contract's, whose receipts record the case fraction (``ogstores.bundle.COUNTED_REPAIRS``).
COUNTED = tuple(COUNTED_REPAIRS)
#: Repairs that divide by sqrt(2p(1-p)) row by row, then multiply by a constant from k.
GENOTYPE_SD = ("per_genotype_sd", "per_genotype_sd_standardised", "per_genotype_sd_lmor")
REVIEW_COLUMNS = ("analysis_id", "source_file", "repair", "n_cases", "n_controls", "source", "reason")
#: How a file names chromosome X. ``blank_chromosome_x`` blanks the effect there, so the engine has
#: none to read, and leaves the row (#640: GCST005626 files betas as odds ratios on X alone).
X_NAMES = (b"X", b"x", b"23", b"chrX")
COUNT_NAMES = (
    "rows_read", "rows_written", "rows_lost", "se_blanked", "se_retained_p_zero",
    "se_retained_beta_zero", "se_retained_p_one", "se_retained_missing_p",
    "se_retained_invalid_p", "se_retained_no_effect", "rows_scaled",
    "rows_blanked_no_frequency", "intervals_blanked_not_beta_scale",
    "se_retained_multiple_cohorts", "neff_precision_rows", "se_retained_no_derived_se",
    "rows_kept_unusable", "rows_reversed", "rows_blanked_near_half",
    "rows_blanked_no_sample_size", "z_p_rows_compared", "z_p_rows_disagree", "rows_blanked_zero_ratio",
    "rows_blanked_no_z", "rows_negative_in_ratio_column", "rows_blanked_chromosome_x",
)
#: The engine's missing cells (``opengwasdb.stats.MISSING_STATISTICS``), after trimming.
MISSING_TOKENS = (b"", b".", b"NA", b"NaN", b"nan", b"None")
#: The GWAS Catalog's corrected copies write ``#NA`` in a cell they emptied. The engine's
#: reader takes it as it takes any cell that is not a number: no value, so a stored SE of
#: ``#NA`` is no SE, and it derives one from P as it does for ``NA``. It is read as no value
#: here too, without parsing it cell by cell, and a check that a column is blank counts it.
CATALOG_MISSING = b"#NA"
#: The engine's effect spellings, matched after trimming (``effect_source._EFFECT_COLUMNS``).
BETA_SPELLINGS = ("beta", "BETA")
ODDS_RATIO_SPELLINGS = ("odds_ratio",)
Z_SPELLINGS = ("z_score", "Zscore", "ZScore", "z")
#: Read by their exact names, as the engine reads its statistics.
STATISTIC_COLUMNS = ("standard_error", "ci_lower", "ci_upper", "effect_allele_frequency", "p_value", "HetPVal")
#: beta = z/sqrt(2pq Neff) with Neff = 4Nk(1-k) is z/(2 sqrt(2pq N k(1-k))): half the log
#: odds ratio a logistic model gives, whose SE is 1/sqrt(2pq N k(1-k)). So beta and SE are
#: doubled; Z = beta/SE is unchanged. Fixed by the derivation, never entered in a review.
NEFF_FACTOR = 2.0
#: The engine's 97.5% normal quantile (``opengwasdb.stats.Z_975``), which a 95% interval spans twice.
Z_975 = 1.959963984540054
NEFF_TOLERANCE = 0.15
#: Owner, 27 December 2026 (#643). An effect per SD of genotype becomes per allele divided by
#: sqrt(2p(1-p)). Two more constants follow from the case fraction k:
#: - per_genotype_sd_standardised: the phenotype was standardised too, so its 0/1 SD
#:   sqrt(k(1-k)) is put back and the linear effect taken to log odds (ADR 0046 §9's 1/(k(1-k))):
#:   sqrt(k(1-k)) / (k(1-k)) = 1/sqrt(k(1-k)). A per-SD-of-genotype, per-SD-of-phenotype
#:   linear SE is 1/sqrt(N) at any frequency, so median(SE) x sqrt(N) must be within 5% of 1.
#: - per_genotype_sd_lmor: the doubly standardised effect was taken to log odds by a
#:   conversion for per-allele effects, 1/(k(1-k)) applied to a per-SD-of-phenotype beta; undoing
#:   the phenotype SD it never had leaves sqrt(k(1-k)): k(1-k) / sqrt(k(1-k)). Its SE x sqrt(N)
#:   is then 1/(k(1-k)), within 5%.
#: Both are first-order and overshoot for a very strong effect (the review's README).
SE_SQRT_N_TOLERANCE = 0.05
#: Which allele was the minor one in the study's own sample is not known this close to 0.5.
NEAR_HALF = 0.02
#: The GWAS Catalog's harmonisation codes for a row whose alleles it swapped: it reversed beta
#: and the frequency there, and in the files this repair is for, not the z-score.
SWAPPED_CODES = (6, 8, 11, 13)
#: z_to_beta (owner, 27 December 2026, #643): beta = z/sqrt(2p(1-p)(n + z^2)), SE = 1/sqrt(2p(1-p)(n + z^2)),
#: per SD of the trait, the formula the engine uses for a z_score column
#: (``effect_source.derive_z_score_effect``). The file is a Z-score file only if its SE is exactly 1
#: on every row (the copies we hold) or blank on every row (the Catalog's corrected copy, 30 November
#: 2026, whose z-score column has one of these names), and its |z| is the z of its P: a row disagrees
#: by more than Z_P_DIFFERENCE, and at most a fraction Z_P_TOLERANCE of rows may (the 24 files: 0 to
#: 262 of 13.5 million).
CORRECTED_Z_SPELLINGS = ("z-score", *Z_SPELLINGS)
SAMPLE_SIZE_SPELLINGS = ("n", "N")
Z_P_DIFFERENCE = 1e-5
Z_P_TOLERANCE = 1e-4
#: or_to_log_or: |median(ln |beta|)| at most this, so the median |beta| is within about 5% of 1.
OR_CENTRE_TOLERANCE = 0.05
#: or_to_log_or: at most this share of the converted |beta| under OR_SMALL_BETA. An odds ratio
#: is never near 0, and an ordinary beta nearly always is, so a file of betas near +-1 that
#: passes the centring still fails here. Chosen from real files (#643): GCST002047 has none,
#: and 59 of 61 sampled GWAS Catalog odds_ratio columns 0.04% or fewer (the other two hold log
#: odds ratios, and fail the centring); 279 of 285 sampled beta columns have more than 1%,
#: and the 6 others fail the centring.
OR_SMALL_BETA = 0.1
OR_SMALL_SHARE = 0.01
BAND_BYTES = 8 << 20

READ_BYTES = 4 << 20
#: A numeric cell longer than this is gathered cell by cell rather than as a fixed-width array.
WIDE_CELL = 48
#: Level 1: a band's numbers rewritten to 17 digits compress at 6 times level 6's speed for 10% more
#: bytes (measured on GCST90278651's copy), and compression was 73% of a band's time.
COMPRESS_LEVEL = 1


class RepairError(ValueError):
    """A reviewed repair or its source cannot be applied without guessing."""


@dataclass(frozen=True)
class ReviewedRepair:
    analysis_id: str
    source_file: Path
    repair: str
    n_cases: str
    n_controls: str
    source: str
    reason: str


def _number(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        return math.nan
    return value if math.isfinite(value) else math.nan


def read_reviewed(path: Path) -> list[ReviewedRepair]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if tuple(reader.fieldnames or ()) != REVIEW_COLUMNS:
            raise RepairError(f"{path}: expected exactly the columns {', '.join(REVIEW_COLUMNS)}")
        rows = [ReviewedRepair(**{**row, "source_file": Path(row["source_file"])}) for row in reader]
    seen: set[str] = set()
    for row in rows:
        if not row.analysis_id or Path(row.analysis_id).name != row.analysis_id:
            raise RepairError(f"{path}: an analysis_id is empty or is not a file name")
        if row.analysis_id in seen:
            raise RepairError(f"{path}: repeated analysis_id {row.analysis_id}; combined repairs are not supported")
        seen.add(row.analysis_id)
        if row.repair not in REPAIRS:
            raise RepairError(f"{row.analysis_id}: unknown repair {row.repair!r}")
        if not row.source.strip() or not row.reason.strip():
            raise RepairError(f"{row.analysis_id}: the review needs a source and a reason")
        if row.repair in COUNTED:
            cases, controls = _number(row.n_cases), _number(row.n_controls)
            if not cases > 0 or not controls > 0:
                raise RepairError(f"{row.analysis_id}: {row.repair} needs positive case and control counts")
    return rows


def _case_fraction(review: ReviewedRepair) -> float | None:
    if review.repair not in COUNTED:
        return None
    cases, controls = _number(review.n_cases), _number(review.n_controls)
    return cases / (cases + controls)


# --- The header ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """Where a source's header puts each cell a repair reads, and the repair's constant."""

    repair: str
    fields: int
    factor: float
    columns: dict[str, int]
    #: Header cells the repair renames, ``(index, new name)``: z_to_beta's corrected-copy z-score
    #: column becomes the ``beta`` it then holds.
    rename: tuple[tuple[int, str], ...] = ()
    #: z_to_beta: ``beta_with_se_1`` or ``z_score_with_se_blank``, the form the file has.
    form: str = ""

    def at(self, name: str) -> int | None:
        return self.columns.get(name)


def _spelled(names: list[str], spellings: tuple[str, ...]) -> int | None:
    """The one column spelled one of ``spellings`` once trimmed; refuses a repeat or two spellings."""
    found = [index for index, name in enumerate(names) if name.strip() in spellings]
    if len(found) > 1:
        raise RepairError(f"the header names {' and '.join(names[i] for i in found)}: the effect is ambiguous")
    return found[0] if found else None


def plan_for(header: bytes, repair: str, factor: float) -> Plan:
    """Resolve the columns a repair reads, as the engine resolves them, or refuse."""
    if b'"' in header:
        raise RepairError("the header is quoted; quoted numeric cells are not supported")
    try:
        names = header.rstrip(b"\r\n").decode("utf-8").split("\t")
    except UnicodeDecodeError as error:
        raise RepairError(f"the header is not UTF-8: {error}") from None
    columns: dict[str, int] = {}
    for name in STATISTIC_COLUMNS:
        found = [index for index, cell in enumerate(names) if cell == name]
        if len(found) > 1:
            raise RepairError(f"the header names {name} more than once")
        if found:
            columns[name] = found[0]
    beta, odds_ratio = _spelled(names, BETA_SPELLINGS), _spelled(names, ODDS_RATIO_SPELLINGS)
    if beta is not None:
        columns["beta"] = beta
    if odds_ratio is not None:
        columns["odds_ratio"] = odds_ratio
    if repair == "z_to_beta":
        return _z_plan(names, columns, factor)
    if repair == "or_to_log_or":
        if beta is None or "standard_error" not in columns:
            raise RepairError("or_to_log_or reads the odds ratio the beta column holds, and its standard_error")
        return Plan(repair, len(names), factor, columns)
    z = _spelled(names, Z_SPELLINGS) if beta is None and odds_ratio is None else None
    if repair == "reverse_swapped_z":
        if z is None:
            raise RepairError("reverse_swapped_z: the engine reads its beta or odds_ratio, not its z-score")
        found = [index for index, cell in enumerate(names) if cell == "hm_code"]
        if len(found) != 1:
            raise RepairError(f"the source has {'no' if not found else 'more than one'} hm_code column")
        return Plan(repair, len(names), factor, {**columns, "z": z, "hm_code": found[0]})
    if z is not None:
        raise RepairError("the effect is a z-score, from which the engine derives beta and SE; no repair applies")

    def need(*wanted: str) -> None:
        for name in wanted:
            if name not in columns:
                raise RepairError(f"the source has no {name} column")

    if repair.startswith("se_from_p"):
        need("standard_error", "p_value")
        if repair == "se_from_p_single_cohort":
            need("HetPVal")
        if beta is None and odds_ratio is None:
            raise RepairError("the source has neither beta nor odds_ratio")
    elif repair in (*GENOTYPE_SD, "neff_z_to_log_or"):
        need("beta", "standard_error", "effect_allele_frequency")
    elif repair in REVERSALS:
        if beta is None and odds_ratio is None:
            raise RepairError("the source has neither beta nor odds_ratio")
        if repair == "reverse_common_allele":
            need("effect_allele_frequency")
    elif repair == "blank_chromosome_x":
        if beta is None and odds_ratio is None:
            raise RepairError("the source has neither beta nor odds_ratio")
        found = [index for index, cell in enumerate(names) if cell == "chromosome"]
        if len(found) != 1:
            raise RepairError(f"the source has {'no' if not found else 'more than one'} chromosome column")
        columns["chromosome"] = found[0]
    elif repair == "beta_in_odds_ratio":
        need("odds_ratio", "standard_error", "p_value")
        if beta is not None:
            raise RepairError("the source has a beta column already")
        found = [index for index, cell in enumerate(names) if cell == "hm_code"]
        if len(found) != 1:
            raise RepairError(f"the source has {'no' if not found else 'more than one'} hm_code column")
        columns["hm_code"] = found[0]
        return Plan(repair, len(names), factor, columns, rename=((columns["odds_ratio"], "beta"),))
    elif repair == "inverse_se":
        need("beta", "standard_error", "p_value")
    else:
        need("beta", "standard_error")
    return Plan(repair, len(names), factor, columns)


def _z_plan(names: list[str], columns: dict[str, int], factor: float) -> Plan:
    """Where a Z-score file holds z, its SE, frequency and per-row n, and which form it has."""
    if "odds_ratio" in columns:
        raise RepairError("z_to_beta: the file has an odds_ratio column, so its effect is not only a z-score")
    n = _spelled(names, SAMPLE_SIZE_SPELLINGS)
    if n is None:
        raise RepairError("z_to_beta: the source has no per-row n column")
    for name in ("standard_error", "effect_allele_frequency", "p_value"):
        if name not in columns:
            raise RepairError(f"z_to_beta: the source has no {name} column")
    if "beta" in columns:
        # The copies we hold: z in beta, SE 1; a Zscore beside it is the unflipped duplicate.
        return Plan("z_to_beta", len(names), factor, {**columns, "z": columns["beta"], "n": n},
                    form="beta_with_se_1")
    z = _spelled(names, CORRECTED_Z_SPELLINGS)
    if z is None:
        raise RepairError("z_to_beta: the source has neither beta nor a z-score column")
    return Plan("z_to_beta", len(names), factor, {**columns, "z": z, "n": n},
                rename=((z, "beta"),), form="z_score_with_se_blank")


def output_header(header: bytes, plan: Plan) -> bytes:
    """The copy's header: the source's, but for the cells the plan renames (``beta_in_odds_ratio``'s
    odds_ratio, ``z_to_beta``'s z-score column). A renamed cell keeps the bytes around its name, so
    every other byte, line ending included, is the source's."""
    if not plan.rename:
        return header
    cells = header.split(b"\t")
    for index, name in plan.rename:
        cells[index] = cells[index].replace(cells[index].strip(), name.encode("utf-8"))
    return b"\t".join(cells)


# --- One band -----------------------------------------------------------------------------


@dataclass
class Band:
    """One band's compressed copy, its counts and a guard's sample.

    The sample is 2pq SE^2 for Neff, ``||beta/SE| - |z(P)||`` for ``beta_in_odds_ratio`` and ``inverse_se``, else SE.
    """

    member: bytes
    counts: dict[str, int]
    variances: np.ndarray
    pid: int


class _Lines:
    """A band's lines and the byte span of each cell, from one pass over its bytes."""

    def __init__(self, band: bytes, plan: Plan, first_line: int) -> None:
        self.band, self.first_line = band, first_line
        self.buf = buf = np.frombuffer(band, np.uint8)
        ends = np.flatnonzero(buf == 10)
        if not band.endswith(b"\n"):
            ends = np.append(ends, len(buf))
        self.rows = rows = len(ends)
        starts = np.zeros(rows, np.int64)
        starts[1:] = ends[:-1] + 1
        quotes = np.flatnonzero(buf == 0x22)
        if quotes.size:
            raise RepairError(
                f"line {self.line_of(quotes[0], ends)} has a quote, which the engine would unquote; "
                "quoted numeric cells are not supported"
            )
        content_end = ends.copy()
        crlf = (ends > starts) & (buf[np.maximum(ends - 1, 0)] == 13)
        content_end[crlf] -= 1
        returns = np.flatnonzero(buf == 13)
        if returns.size != int(crlf.sum()):
            stray = returns[~np.isin(returns, ends[crlf] - 1)][0]
            raise RepairError(f"line {self.line_of(stray, ends)} has a carriage return inside it")
        tabs = np.flatnonzero(buf == 9)
        per_line = np.bincount(np.searchsorted(ends, tabs), minlength=rows)
        ragged = np.flatnonzero(per_line != plan.fields - 1)
        if ragged.size:
            row = int(ragged[0])
            raise RepairError(f"line {first_line + row} has {per_line[row] + 1} fields, expected {plan.fields}")
        self.starts, self.content_end = starts, content_end
        self.grid = tabs.reshape(rows, plan.fields - 1)
        self.fields = plan.fields

    def line_of(self, offset: int, ends: np.ndarray) -> int:
        return self.first_line + int(np.searchsorted(ends, offset))

    def span(self, column: int) -> tuple[np.ndarray, np.ndarray]:
        start = self.starts if column == 0 else self.grid[:, column - 1] + 1
        end = self.content_end if column == self.fields - 1 else self.grid[:, column]
        return start, end

    def numbers(self, column: int, also_missing: tuple[bytes, ...] = ()) -> tuple[np.ndarray, np.ndarray]:
        """A column's values (NaN where missing or not a number; infinities kept) and its missing mask.

        The mask is the engine's missing cells, and ``also_missing``'s too.
        """
        start, end = self.span(column)
        length = end - start
        width = int(length.max()) if self.rows else 0
        if width == 0:
            return np.full(self.rows, np.nan), np.ones(self.rows, bool)
        if width > WIDE_CELL:
            cells = [self.band[s:e] for s, e in zip(start.tolist(), end.tolist())]
            odd = [index for index, cell in enumerate(cells) if not _printable(cell)]
            self._refuse_odd(odd[0] if odd else None)
            text = np.array(cells, dtype=f"S{width}")
        else:
            offsets = np.arange(width)
            inside = offsets < length[:, None]
            chars = np.zeros((self.rows, width), np.uint8)
            chars[inside] = self.buf[(start[:, None] + offsets)[inside]]
            odd_rows = np.flatnonzero((inside & ((chars < 0x20) | (chars > 0x7E))).any(axis=1))
            self._refuse_odd(int(odd_rows[0]) if odd_rows.size else None)
            text = chars.view(f"S{width}").ravel()
        stripped = np.char.strip(text)
        missing = np.isin(stripped, MISSING_TOKENS)
        catalog = stripped == CATALOG_MISSING
        candidates = np.where(missing | catalog, b"nan", stripped)
        if also_missing:
            missing |= np.isin(stripped, also_missing)
        try:
            values = candidates.astype(np.float64)
        except ValueError:
            values = np.array([_float(cell) for cell in candidates.tolist()], dtype=np.float64)
        return values, missing

    def _refuse_odd(self, row: int | None) -> None:
        if row is not None:
            raise RepairError(
                f"line {self.first_line + row} has a control or non-ASCII byte in a number, "
                "which this tool cannot read as the engine does"
            )


def _printable(cell: bytes) -> bool:
    return all(0x20 <= byte <= 0x7E for byte in cell)


def _float(cell: bytes) -> float:
    try:
        return float(cell)
    except ValueError:
        return math.nan


class _Edits:
    """Replacement cells for one band, spliced between the bytes they leave as they were."""

    def __init__(self, lines: _Lines) -> None:
        self.lines = lines
        self.starts: list[np.ndarray] = []
        self.ends: list[np.ndarray] = []
        self.values: list[bytes] = []

    def blank(self, column: int | None, rows: np.ndarray) -> None:
        if column is None or not rows.any():
            return
        start, end = self.lines.span(column)
        self.starts.append(start[rows])
        self.ends.append(end[rows])
        self.values.extend([b""] * int(rows.sum()))

    def scale(self, column: int, rows: np.ndarray, values: np.ndarray, factor: np.ndarray | float) -> None:
        """Write ``values * factor`` at ``rows``, as C's ``%.17g``: enough digits to round-trip."""
        if not rows.any():
            return
        start, end = self.lines.span(column)
        scaled = values[rows] * (factor[rows] if isinstance(factor, np.ndarray) else factor)
        self.starts.append(start[rows])
        self.ends.append(end[rows])
        self.values.extend([b"%.17g" % value for value in scaled.tolist()])

    def write(self, column: int, rows: np.ndarray, values: np.ndarray) -> None:
        """Write ``values`` at ``rows``, with enough digits to round-trip."""
        self.scale(column, rows, values, 1.0)

    def negate(self, column: int, rows: np.ndarray) -> None:
        """Change only the sign of each number at ``rows``: its digits stay the source's."""
        start, end = self.lines.span(column)
        buf = self.lines.buf
        first = np.flatnonzero(rows & (end > start))
        at = start[first]
        while (padded := buf[at] == 0x20).any():
            at = at + padded
        minus, plus = buf[at] == 0x2D, buf[at] == 0x2B
        self.starts.append(at)
        self.ends.append(at + (minus | plus))
        self.values.extend(np.where(minus, b"", b"-").tolist())

    def apply(self) -> bytes:
        """The band with each replaced cell spliced in, every other byte as it was."""
        band = self.lines.band
        if not self.values:
            return band
        starts, ends = np.concatenate(self.starts), np.concatenate(self.ends)
        order = np.argsort(starts, kind="stable")
        # Pieces alternate: the original bytes up to a cell, then its replacement.
        kept_from = np.concatenate(([0], ends[order])).tolist()
        kept_to = np.concatenate((starts[order], [len(band)])).tolist()
        view = memoryview(band)
        pieces: list[bytes | memoryview] = [b""] * (2 * len(order) + 1)
        pieces[0::2] = [view[a:b] for a, b in zip(kept_from, kept_to)]
        pieces[1::2] = [self.values[i] for i in order.tolist()]
        return b"".join(pieces)


def _effect(lines: _Lines, plan: Plan) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The row's beta, whether it came from ``odds_ratio``, and that ratio (the engine's ``_row_effect``)."""
    beta = np.full(lines.rows, np.nan)
    if plan.at("beta") is not None:
        values, _ = lines.numbers(plan.at("beta"))
        beta = np.where(np.isfinite(values), values, np.nan)
    from_ratio = np.zeros(lines.rows, bool)
    ratio = np.full(lines.rows, np.nan)
    if plan.at("odds_ratio") is not None:
        ratio, _ = lines.numbers(plan.at("odds_ratio"))
        from_ratio = ~np.isfinite(beta) & np.isfinite(ratio) & (ratio > 0)
        with np.errstate(divide="ignore", invalid="ignore"):
            beta = np.where(from_ratio, np.log(np.where(from_ratio, ratio, 1.0)), beta)
    return beta, from_ratio, ratio


def _column(lines: _Lines, plan: Plan, name: str) -> np.ndarray:
    """A statistic column's values, or NaN on every row when the file has none."""
    if plan.at(name) is None:
        return np.full(lines.rows, np.nan)
    return lines.numbers(plan.at(name))[0]


def _p_derives_se(effect: np.ndarray, p: np.ndarray) -> np.ndarray:
    """Where the engine derives a positive, finite SE from effect and P (``_se_from_p_value``).

    ``|beta| / -Phi^-1(p / 2)``, by the engine's own call: P must lie in (0, 1) and
    the effect be non-zero, and the result must itself be positive and finite. P
    of 5e-324 is positive, but halving it gives zero, and with it no SE.
    """
    usable = np.isfinite(p) & (p > 0) & (p < 1) & np.isfinite(effect) & (effect != 0)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        se = np.abs(effect) / -ndtri(np.where(usable, p, 0.5) / 2.0)
    return usable & np.isfinite(se) & (se > 0)


def _interval_gives_se(effect: np.ndarray, low: np.ndarray, high: np.ndarray,
                       ratio: np.ndarray | None = None) -> np.ndarray:
    """Where a 95% interval around the row's own effect gives the engine an SE.

    On a beta's scale the bounds are divided as they stand; on an odds ratio's
    (``ratio`` given) they are logged, so the lower bound must be positive.
    """
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        if ratio is None:
            value, width = effect, (high - low) / (2.0 * Z_975)
        else:
            positive = low > 0
            value = ratio
            width = (np.log(np.where(positive, high, 1.0)) - np.log(np.where(positive, low, 1.0))) / (2.0 * Z_975)
            width = np.where(positive, width, np.nan)
        return (np.isfinite(low) & np.isfinite(high) & (low < high) & (low <= value) & (value <= high)
                & np.isfinite(width) & (width > 0))


def _usable(effect: np.ndarray, se: np.ndarray, interval: np.ndarray, p: np.ndarray) -> np.ndarray:
    """Where the engine has an effect and a precision: a positive SE, the interval, or one from P."""
    return np.isfinite(effect) & ((np.isfinite(se) & (se > 0)) | interval | _p_derives_se(effect, p))


def _se_from_p(lines: _Lines, plan: Plan, edits: _Edits, counts: dict[str, int]) -> None:
    """Blank SE and interval where the engine then derives a positive, finite SE from beta and P."""
    targets = np.ones(lines.rows, bool)
    if plan.repair == "se_from_p_single_cohort":
        # METAL writes HetPVal 1 for a variant one cohort contributed.
        het, _ = lines.numbers(plan.at("HetPVal"))
        targets = het == 1
        counts["se_retained_multiple_cohorts"] = int((~targets).sum())
    p, p_missing = lines.numbers(plan.at("p_value"))
    effect, _, _ = _effect(lines, plan)
    p_zero = targets & (p == 0)
    p_one = targets & (p == 1)
    missing = targets & p_missing
    usable_p = targets & (p > 0) & (p < 1)
    invalid = targets & ~p_zero & ~p_one & ~missing & ~usable_p
    no_effect = usable_p & ~np.isfinite(effect)
    # A beta of +-DBL_MIN is a source's 0 (`NEAR_ZERO_EFFECT`), and an SE the Store would hold as 0
    # is no SE: in both the reported one stays (#643).
    beta_zero = usable_p & np.isfinite(effect) & (np.abs(effect) <= NEAR_ZERO_EFFECT)
    derivable = usable_p & np.isfinite(effect) & ~beta_zero
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        derived = (np.abs(effect) / -ndtri(np.where(derivable, p, 0.5) / 2.0)).astype(np.float32)
    blanked = derivable & _p_derives_se(effect, p) & np.isfinite(derived) & (derived > 0)
    for name in ("standard_error", "ci_lower", "ci_upper"):
        edits.blank(plan.at(name), blanked)
    counts.update(
        se_blanked=int(blanked.sum()), se_retained_p_zero=int(p_zero.sum()),
        se_retained_p_one=int(p_one.sum()), se_retained_missing_p=int(missing.sum()),
        se_retained_invalid_p=int(invalid.sum()), se_retained_no_effect=int(no_effect.sum()),
        se_retained_beta_zero=int(beta_zero.sum()),
        se_retained_no_derived_se=int((derivable & ~blanked).sum()),
    )


def _scale(lines: _Lines, plan: Plan, edits: _Edits, counts: dict[str, int]) -> np.ndarray:
    """Scale beta, SE and a beta-scale interval; return a guard's sample.

    A row the engine cannot use as it stands is kept byte for byte and counted.
    A row it can use must stay usable once scaled, or the file is refused.
    """
    beta, from_ratio, ratio = _effect(lines, plan)
    beta_cells, _ = lines.numbers(plan.at("beta"))
    se, _ = lines.numbers(plan.at("standard_error"))
    p = _column(lines, plan, "p_value")
    rows = np.ones(lines.rows, bool)
    factor: np.ndarray | float = plan.factor
    variances = np.empty(0)
    if plan.repair in (*GENOTYPE_SD, "neff_z_to_log_or"):
        frequency, _ = lines.numbers(plan.at("effect_allele_frequency"))
        usable = np.isfinite(frequency) & (frequency > 0) & (frequency < 1)
        if plan.repair in GENOTYPE_SD:
            rows = usable
            # The odds ratio goes too: with beta blank, the engine would read it on the old scale.
            for name in ("beta", "odds_ratio", "standard_error", "ci_lower", "ci_upper"):
                edits.blank(plan.at(name), ~usable)
            counts["rows_blanked_no_frequency"] = int((~usable).sum())
            with np.errstate(divide="ignore", invalid="ignore"):
                factor = plan.factor / np.sqrt(2 * frequency * (1 - frequency))
            if plan.repair != "per_genotype_sd":
                # The guard's sample: every positive SE, as the source reports it.
                variances = se[np.isfinite(se) & (se > 0)]
        else:
            min_maf = _min_maf()
            common = (frequency >= min_maf) & (frequency <= 1 - min_maf) & np.isfinite(se) & (se > 0)
            variances = 2 * frequency[common] * (1 - frequency[common]) * se[common] * se[common]
    present = np.zeros(lines.rows, bool)
    bounds = {}
    for name in ("ci_lower", "ci_upper"):
        if plan.at(name) is not None:
            bounds[name] = lines.numbers(plan.at(name))
            present |= ~bounds[name][1]
    low, high = (bounds[name][0] if name in bounds else np.full(lines.rows, np.nan)
                 for name in ("ci_lower", "ci_upper"))
    enclosing = _interval_gives_se(beta, low, high) & ~from_ratio
    interval = enclosing | (from_ratio & _interval_gives_se(beta, low, high, ratio))
    before = _usable(beta, se, interval, p)
    kept = rows & ~before
    rows &= before
    if (rows & from_ratio).any():
        row = int(np.flatnonzero(rows & from_ratio)[0])
        raise RepairError(f"line {lines.first_line + row}: {plan.repair} refuses an effect held as an odds ratio")
    multiplier = factor if isinstance(factor, np.ndarray) else np.full(lines.rows, factor)
    with np.errstate(over="ignore", invalid="ignore"):
        after = _usable(beta * multiplier, se * multiplier,
                        _interval_gives_se(beta * multiplier, low * multiplier, high * multiplier) & enclosing, p)
    lost = rows & ~after
    if lost.any():
        row = int(np.flatnonzero(lost)[0])
        raise RepairError(f"line {lines.first_line + row}: {plan.repair} would take away the row's usable precision")
    dropped = rows & present & ~enclosing
    edits.scale(plan.at("beta"), rows, beta_cells, factor)
    edits.scale(plan.at("standard_error"), rows & np.isfinite(se), se, factor)
    for name, (values, _) in bounds.items():
        edits.scale(plan.at(name), rows & enclosing, values, factor)
        edits.blank(plan.at(name), dropped)
    counts["intervals_blanked_not_beta_scale"] = int(dropped.sum())
    counts["rows_scaled"] = int(rows.sum())
    counts["rows_kept_unusable"] = int(kept.sum())
    counts["neff_precision_rows"] = len(variances) if plan.repair == "neff_z_to_log_or" else 0
    return variances


def _reverse(lines: _Lines, plan: Plan, edits: _Edits, counts: dict[str, int]) -> None:
    """Turn effects round where the review says they are for the allele the row does not state."""
    if plan.repair == "reverse_swapped_z":
        z, _ = lines.numbers(plan.columns["z"])
        code, _ = lines.numbers(plan.columns["hm_code"])
        unknown = np.flatnonzero(np.isfinite(z) & ~np.isfinite(code))
        if unknown.size:
            raise RepairError(f"line {lines.first_line + int(unknown[0])} has a z-score and no hm_code")
        rows = np.isfinite(z) & (z != 0) & np.isin(code, SWAPPED_CODES)
        edits.negate(plan.columns["z"], rows)
        counts["rows_reversed"] = int(rows.sum())
        return
    rows = np.ones(lines.rows, bool)
    if plan.repair == "reverse_common_allele":
        frequency, _ = lines.numbers(plan.columns["effect_allele_frequency"])
        usable = np.isfinite(frequency) & (frequency > 0) & (frequency < 1)
        # Not `<= NEAR_HALF` on the difference: 0.52 - 0.5 is a hair more than 0.02.
        near = usable & (frequency >= 0.5 - NEAR_HALF) & (frequency <= 0.5 + NEAR_HALF)
        for name in ("beta", "odds_ratio", "standard_error", "ci_lower", "ci_upper"):
            edits.blank(plan.at(name), near | ~usable)
        counts["rows_blanked_no_frequency"] = int((~usable).sum())
        counts["rows_blanked_near_half"] = int(near.sum())
        rows = usable & ~near & (frequency > 0.5)
    effect, from_ratio, ratio = _effect(lines, plan)
    present = np.zeros(lines.rows, bool)
    bounds = {}
    for name in ("ci_lower", "ci_upper"):
        bounds[name] = np.full(lines.rows, np.nan)
        if plan.at(name) is not None:
            bounds[name], missing = lines.numbers(plan.at(name))
            present |= ~missing
    low, high = bounds["ci_lower"], bounds["ci_upper"]
    on_beta = rows & ~from_ratio & _interval_gives_se(effect, low, high)
    on_ratio = rows & from_ratio & _interval_gives_se(effect, low, high, ratio)
    if plan.at("beta") is not None:
        beta, _ = lines.numbers(plan.at("beta"))
        edits.negate(plan.at("beta"), rows & np.isfinite(beta) & (beta != 0))
    if plan.at("odds_ratio") is not None:
        # Beside a beta too: left as it was, it would contradict it.
        inverted = rows & np.isfinite(ratio) & (ratio > 0)
        with np.errstate(divide="ignore", over="ignore", invalid="ignore"):
            reciprocal = 1.0 / ratio
        if not np.isfinite(reciprocal[inverted]).all():
            raise RepairError(f"{plan.repair}: an odds ratio is too small to invert")
        edits.write(plan.at("odds_ratio"), inverted, reciprocal)
    if (on_beta | on_ratio).any():
        with np.errstate(divide="ignore", over="ignore", invalid="ignore"):
            edits.write(plan.at("ci_lower"), on_beta | on_ratio, np.where(on_ratio, 1.0 / high, -high))
            edits.write(plan.at("ci_upper"), on_beta | on_ratio, np.where(on_ratio, 1.0 / low, -low))
    # An interval on neither scale of its own effect cannot be turned round.
    dropped = rows & present & np.isfinite(effect) & ~on_beta & ~on_ratio
    for name in ("ci_lower", "ci_upper"):
        edits.blank(plan.at(name), dropped)
    counts["intervals_blanked_not_beta_scale"] = int(dropped.sum())
    counts["rows_reversed"] = int((rows & np.isfinite(effect) & (effect != 0)).sum())


def _z_to_beta(lines: _Lines, plan: Plan, edits: _Edits, counts: dict[str, int]) -> np.ndarray:
    """Convert a Z-score to per-SD beta and SE by each row's frequency and n; return |z| - z(P) where they disagree.

    A row with no usable z, frequency or n is blanked and counted, never filled in: a
    z-less row's SE of 1 is no precision, and the engine would read it as one.
    """
    z_column, se_column = plan.columns["z"], plan.columns["standard_error"]
    z, _ = lines.numbers(z_column)
    se, blank = lines.numbers(se_column, (CATALOG_MISSING,))
    if plan.form == "beta_with_se_1":
        wrong = np.flatnonzero(se != 1.0)
        if wrong.size:
            raise RepairError(f"line {lines.first_line + int(wrong[0])}: a z-score file's SE is 1 on every row")
    else:
        # Missing, not merely not finite: an infinite SE is a value.
        wrong = np.flatnonzero(~blank)
        if wrong.size:
            raise RepairError(f"line {lines.first_line + int(wrong[0])}: the corrected copy's SE is blank on every row")
    frequency = _column(lines, plan, "effect_allele_frequency")
    n, _ = lines.numbers(plan.columns["n"])
    p = _column(lines, plan, "p_value")
    has_z = np.isfinite(z)
    has_frequency = np.isfinite(frequency) & (frequency > 0) & (frequency < 1)
    has_n = np.isfinite(n) & (n > 0)
    rows = has_z & has_frequency & has_n
    blanked = ~rows
    for name in ("standard_error", "ci_lower", "ci_upper"):
        edits.blank(plan.at(name), blanked)
    edits.blank(z_column, blanked)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        se_new = 1.0 / np.sqrt(2.0 * frequency * (1.0 - frequency) * (n + z * z))
        beta_new = z * se_new
    edits.write(z_column, rows, beta_new)
    edits.write(se_column, rows, se_new)
    # An interval beside a z-score is not on beta's scale.
    intervals = np.zeros(lines.rows, bool)
    for name in ("ci_lower", "ci_upper"):
        if plan.at(name) is not None:
            intervals |= ~lines.numbers(plan.at(name))[1]
    for name in ("ci_lower", "ci_upper"):
        edits.blank(plan.at(name), rows & intervals)
    compared = has_z & np.isfinite(p) & (p > 0) & (p <= 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        difference = np.abs(np.abs(z) - -ndtri(np.where(compared, p, 1.0) / 2.0))
    disagree = compared & ~(difference <= Z_P_DIFFERENCE)
    counts.update(
        rows_scaled=int(rows.sum()), rows_blanked_no_frequency=int((has_z & ~has_frequency).sum()),
        rows_blanked_no_sample_size=int((has_z & has_frequency & ~has_n).sum()),
        rows_blanked_no_z=int((~has_z).sum()), intervals_blanked_not_beta_scale=int((rows & intervals).sum()),
        z_p_rows_compared=int(compared.sum()), z_p_rows_disagree=int(disagree.sum()),
    )
    return difference[disagree]


def _or_to_log_or(lines: _Lines, plan: Plan, edits: _Edits, counts: dict[str, int]) -> np.ndarray:
    """Write ln(|beta|^sign(beta)) where beta holds an odds ratio, negated where harmonisation swapped
    the alleles; return each converted |beta| for the guard. The SE is already on the log scale."""
    if plan.at("odds_ratio") is not None:
        ratio, missing = lines.numbers(plan.at("odds_ratio"))
        given = np.flatnonzero(~missing)
        if given.size:
            raise RepairError(
                f"line {lines.first_line + int(given[0])}: the file has its own odds_ratio, so its beta is not "
                "the only place it holds the effect"
            )
    beta, _ = lines.numbers(plan.at("beta"))
    usable = np.isfinite(beta)
    zero = usable & (beta == 0)
    rows = usable & ~zero
    for name in ("beta", "standard_error", "ci_lower", "ci_upper"):
        edits.blank(plan.at(name), zero)
    with np.errstate(divide="ignore", invalid="ignore"):
        log_or = np.sign(beta) * np.log(np.abs(beta))
    edits.write(plan.at("beta"), rows, log_or)
    intervals = np.zeros(lines.rows, bool)
    for name in ("ci_lower", "ci_upper"):
        if plan.at(name) is not None:
            intervals |= ~lines.numbers(plan.at(name))[1]
    for name in ("ci_lower", "ci_upper"):
        edits.blank(plan.at(name), rows & intervals)
    counts.update(
        rows_scaled=int(rows.sum()), rows_blanked_zero_ratio=int(zero.sum()),
        rows_kept_unusable=int((~usable).sum()), intervals_blanked_not_beta_scale=int((rows & intervals).sum()),
    )
    return np.abs(beta[rows])


def _beta_from_ratio_column(lines: _Lines, plan: Plan, edits: _Edits, counts: dict[str, int]) -> np.ndarray:
    """Undo the inversion of swapped rows; return how far each row's |beta/SE| is from its P-value's |z|."""
    value, _ = lines.numbers(plan.columns["odds_ratio"])
    se, _ = lines.numbers(plan.columns["standard_error"])
    p, _ = lines.numbers(plan.columns["p_value"])
    code, _ = lines.numbers(plan.columns["hm_code"])
    unknown = np.flatnonzero(np.isfinite(value) & ~np.isfinite(code))
    if unknown.size:
        raise RepairError(f"line {lines.first_line + int(unknown[0])} has an effect and no hm_code")
    counts["rows_negative_in_ratio_column"] = int((np.isfinite(value) & (value < 0)).sum())
    swapped = np.isin(code, SWAPPED_CODES)
    if (swapped & (value == 0)).any():
        raise RepairError(f"line {lines.first_line + int(np.flatnonzero(swapped & (value == 0))[0])} holds 0 for an inverted beta")
    inverted = swapped & ~np.isnan(value)
    beta = np.where(inverted, -1.0 / np.where(inverted, value, 1.0), value)
    edits.write(plan.columns["odds_ratio"], inverted, beta)
    counts["rows_reversed"] = int(inverted.sum())
    # The bounds changed places when they were inverted; -1/bound puts each back on its own side.
    for name in ("ci_lower", "ci_upper"):
        if plan.at(name) is not None:
            bound, _ = lines.numbers(plan.at(name))
            usable = swapped & np.isfinite(bound) & (bound != 0)
            edits.write(plan.at(name), usable, -1.0 / np.where(usable, bound, 1.0))
            edits.blank(plan.at(name), swapped & ~usable)
    return _z_apart(beta, se, p)


def _z_apart(beta: np.ndarray, se: np.ndarray, p: np.ndarray) -> np.ndarray:
    """How far |beta/SE| is from the P-value's |z|, on the rows that have all three."""
    rows = np.isfinite(beta) & np.isfinite(se) & (se > 0) & (p > 1e-300) & (p < 1)
    return np.abs(np.abs(beta[rows] / se[rows]) + ndtri(p[rows] / 2.0))


def _inverse_se(lines: _Lines, plan: Plan, edits: _Edits, counts: dict[str, int]) -> np.ndarray:
    """Write 1/SE where the column holds the SE's reciprocal; return how far each telling row's z is then from its P's.

    A cell that is no positive number has no reciprocal to take, and is kept and counted. One whose
    reciprocal the Store could not hold (not positive as a float32, or over `LARGEST_STORED_SE`)
    refuses the file. An interval stays where it is the corrected SE's, and goes where it is not. A row
    whose z is much the same either way tells nothing, and is returned only if it fits neither.
    """
    beta, _ = lines.numbers(plan.at("beta"))
    written, _ = lines.numbers(plan.at("standard_error"))
    rows = np.isfinite(written) & (written > 0)
    with np.errstate(over="ignore"):
        se = 1.0 / np.where(rows, written, np.nan)
        stored = se.astype(np.float32)
    lost = np.flatnonzero(rows & ~((stored <= LARGEST_STORED_SE) & (stored > 0)))
    if lost.size:
        raise RepairError(f"line {lines.first_line + int(lost[0])}: standard_error {written[lost[0]]:g} has no usable "
                          "reciprocal, so the column is not 1/SE throughout")
    edits.write(plan.at("standard_error"), rows, se)
    intervals = np.zeros(lines.rows, bool)
    bounds = [plan.at(name) for name in ("ci_lower", "ci_upper") if plan.at(name) is not None]
    theirs = np.zeros(lines.rows, bool)
    if len(bounds) == 2:
        lower, upper = (lines.numbers(at)[0] for at in bounds)
        half = -ndtri(0.025) * se
        theirs = ((np.abs(beta - half - lower) <= INTERVAL_TOLERANCE * half)
                  & (np.abs(beta + half - upper) <= INTERVAL_TOLERANCE * half))
    for at in bounds:
        intervals |= rows & ~theirs & ~lines.numbers(at)[1]
        edits.blank(at, rows & ~theirs)
    counts.update(rows_scaled=int(rows.sum()), rows_kept_unusable=int((~rows).sum()),
                  intervals_blanked_not_beta_scale=int(intervals.sum()))
    p = _column(lines, plan, "p_value")
    usable = rows & np.isfinite(beta) & (p >= 0) & (p <= 1)
    beta, se, p = np.abs(beta[usable]), se[usable], p[usable]
    z = -ndtri(np.maximum(p, SMALLEST_P) / 2.0)
    exact = p > SMALLEST_P
    off = [np.where(exact, np.abs(either - z), np.maximum(z - either, 0)) for either in (beta / se, beta * se)]
    apart = off[0]
    # A P of 0 bounds |z| from below only, so it tells the two apart where just one of them reaches it.
    telling = np.where(exact, np.abs(beta / se - beta * se) > 2 * BETA_Z_TOLERANCE,
                       (off[0] > BETA_Z_TOLERANCE) != (off[1] > BETA_Z_TOLERANCE))
    return apart[telling | (apart > BETA_Z_TOLERANCE)]


def _blank_x(lines: _Lines, plan: Plan, edits: _Edits, counts: dict[str, int]) -> None:
    """Blank the effect, SE and interval of every chromosome X row; every other byte stays."""
    start, end = lines.span(plan.columns["chromosome"])
    x = np.array([lines.band[s:e].strip() in X_NAMES for s, e in zip(start.tolist(), end.tolist())], bool)
    for name in ("beta", "odds_ratio", "standard_error", "ci_lower", "ci_upper"):
        edits.blank(plan.at(name), x)
    counts["rows_blanked_chromosome_x"] = int(x.sum())


def transform_band(plan: Plan, band: bytes, first_line: int) -> Band:
    """Repair one band of whole data lines and compress it as one gzip member."""
    lines = _Lines(band, plan, first_line)
    counts = dict.fromkeys(COUNT_NAMES, 0)
    counts["rows_read"] = counts["rows_written"] = lines.rows
    edits = _Edits(lines)
    variances = np.empty(0)
    if lines.rows:
        if plan.repair.startswith("se_from_p"):
            _se_from_p(lines, plan, edits, counts)
        elif plan.repair in REVERSALS:
            _reverse(lines, plan, edits, counts)
        elif plan.repair == "blank_chromosome_x":
            _blank_x(lines, plan, edits, counts)
        elif plan.repair == "beta_in_odds_ratio":
            variances = _beta_from_ratio_column(lines, plan, edits, counts)
        elif plan.repair == "z_to_beta":
            variances = _z_to_beta(lines, plan, edits, counts)
        elif plan.repair == "or_to_log_or":
            variances = _or_to_log_or(lines, plan, edits, counts)
        elif plan.repair == "inverse_se":
            variances = _inverse_se(lines, plan, edits, counts)
        else:
            variances = _scale(lines, plan, edits, counts)
    member = zlib.compress(edits.apply(), COMPRESS_LEVEL, wbits=31)
    return Band(member, counts, variances, os.getpid())


# --- One file -----------------------------------------------------------------------------


@dataclass
class Streamed:
    """What one pass over a source wrote and saw."""

    source_sha256: str = ""
    source_bytes: int = 0
    output_sha256: str = ""
    output_bytes: int = 0
    bands: int = 0
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(COUNT_NAMES, 0))
    variances: list[np.ndarray] = field(default_factory=list)
    pids: set[int] = field(default_factory=set)
    form: str = ""


def _open_source(path: Path) -> BinaryIO:
    return path.open("rb", buffering=0)


def _text(raw: BinaryIO, digest, gunzip: bool, streamed: Streamed) -> Iterator[bytes]:
    """The source's text, block by block, checksumming its bytes as they are read."""
    inflate = zlib.decompressobj(31)
    fed = False
    while block := raw.read(READ_BYTES):
        digest.update(block)
        streamed.source_bytes += len(block)
        if not gunzip:
            yield block
            continue
        while block:
            fed = True
            try:
                text = inflate.decompress(block)
            except zlib.error as error:
                raise RepairError(f"the source is not valid gzip: {error}") from None
            if text:
                yield text
            if inflate.eof:
                block, inflate, fed = inflate.unused_data, zlib.decompressobj(31), False
            else:
                block = b""
    if gunzip and fed:
        raise RepairError("the source's gzip stream is truncated")


def _bands(text: Iterator[bytes]) -> Iterator[tuple[bytes, int]]:
    """The header line, then bands of whole lines with each one's first line number."""
    pending = bytearray()
    header: bytes | None = None
    line = 2
    for block in text:
        pending += block
        if header is None:
            end = pending.find(b"\n")
            if end < 0:
                continue
            header = bytes(pending[: end + 1])
            del pending[: end + 1]
            yield header, 1
        while len(pending) >= BAND_BYTES:
            # The last whole line within the band's size, or the one line longer than it.
            cut = pending.rfind(b"\n", 0, BAND_BYTES)
            if cut < 0:
                cut = pending.find(b"\n", BAND_BYTES)
            if cut < 0:
                break
            band = bytes(pending[: cut + 1])
            del pending[: cut + 1]
            yield band, line
            line += band.count(b"\n")
    if header is None:
        if not pending:
            raise RepairError("the source is empty")
        yield bytes(pending), 1
        return
    if pending:
        yield bytes(pending), line


def _done(value: Band) -> Future:
    future: Future = Future()
    future.set_result(value)
    return future


class RepairCancelled(Exception):
    """The run was interrupted: this copy stops and is not published."""


def _min_maf() -> float:
    """The effect-scale screen's common-variant floor, imported when first needed: the screen
    brings pandas, which a process that repairs bands has no other use for."""
    from manifest_generation.effect_scale_screen import MIN_MAF

    return MIN_MAF


def _stop_if(cancelled: threading.Event | None, analysis_id: str = "") -> None:
    if cancelled is not None and cancelled.is_set():
        raise RepairCancelled(f"{analysis_id}: interrupted; nothing published".lstrip(": "))


def stream(source: Path, partial: Path, repair: str, factor: float,
           pool: Executor | None, in_flight: int, cancelled: threading.Event | None = None) -> Streamed:
    """Read ``source`` once and write its repaired copy to ``partial``, band by band, in order."""
    streamed = Streamed()
    source_digest, output_digest = hashlib.sha256(), hashlib.sha256()
    pending: deque[Future] = deque()

    def collect(output: BinaryIO) -> None:
        band = pending.popleft().result()
        output.write(band.member)
        output_digest.update(band.member)
        streamed.output_bytes += len(band.member)
        for name, value in band.counts.items():
            streamed.counts[name] += value
        streamed.variances.append(band.variances)
        streamed.pids.add(band.pid)

    with _open_source(source) as raw, partial.open("wb") as output:
        plan: Plan | None = None
        try:
            for band, line in _bands(_text(raw, source_digest, source.suffix == ".gz", streamed)):
                if plan is None:
                    # The header is a member of its own.
                    plan = plan_for(band, repair, factor)
                    streamed.form = plan.form
                    member = zlib.compress(output_header(band, plan), COMPRESS_LEVEL, wbits=31)
                    output.write(member)
                    output_digest.update(member)
                    streamed.output_bytes += len(member)
                    continue
                while len(pending) >= in_flight:
                    collect(output)
                _stop_if(cancelled)
                streamed.bands += 1
                if pool is None:
                    pending.append(_done(transform_band(plan, band, line)))
                else:
                    pending.append(pool.submit(transform_band, plan, band, line))
            while pending:
                collect(output)
        finally:
            for future in pending:
                future.cancel()
    streamed.source_sha256, streamed.output_sha256 = source_digest.hexdigest(), output_digest.hexdigest()
    return streamed


def _neff_expected(review: ReviewedRepair) -> float | None:
    """4Nk(1-k) from the reviewed counts, for the Neff repair only."""
    if review.repair != "neff_z_to_log_or":
        return None
    cases, controls = _number(review.n_cases), _number(review.n_controls)
    return 4 * cases * controls / (cases + controls)


def _check_neff(review: ReviewedRepair, variances: np.ndarray) -> dict[str, float | int]:
    """Refuse a file whose SE-implied Neff, over common variants, is not the reviewed counts'."""
    if variances.size == 0:
        raise RepairError(
            f"{review.analysis_id}: no row with a frequency from {_min_maf()} to {1 - _min_maf()} "
            "and a positive SE for the Neff guard"
        )
    expected = _neff_expected(review)
    assert expected is not None
    observed = 1 / float(np.median(variances))
    difference = abs(observed - expected) / expected
    if difference > NEFF_TOLERANCE:
        raise RepairError(
            f"{review.analysis_id}: 1/median(2pq SE^2) over frequencies {_min_maf()} to {1 - _min_maf()} "
            f"is {observed:.6g}, more than 15% from 4Nk(1-k) = {expected:.6g}"
        )
    return {
        "neff_precision_rows": int(variances.size), "neff_observed": observed,
        "neff_expected": expected, "neff_relative_difference": difference,
    }


def _se_sqrt_n_expected(review: ReviewedRepair) -> float | None:
    """What median(SE) x sqrt(N) is for the two genotype-SD repairs that read k, else ``None``."""
    k = _case_fraction(review)
    if review.repair == "per_genotype_sd_standardised":
        return 1.0
    if review.repair == "per_genotype_sd_lmor":
        assert k is not None
        return 1 / (k * (1 - k))
    return None


def _check_se_sqrt_n(review: ReviewedRepair, ses: np.ndarray) -> dict[str, float | int]:
    """Refuse a file whose median SE x sqrt(N), N the cases and controls, is not the repair's."""
    if ses.size == 0:
        raise RepairError(f"{review.analysis_id}: no row with a positive SE for the SE x sqrt(N) guard")
    expected = _se_sqrt_n_expected(review)
    assert expected is not None
    observed = float(np.median(ses)) * math.sqrt(_number(review.n_cases) + _number(review.n_controls))
    difference = abs(observed - expected) / expected
    if difference > SE_SQRT_N_TOLERANCE:
        raise RepairError(
            f"{review.analysis_id}: median(SE) x sqrt(N) is {observed:.6g}, more than 5% from the "
            f"{expected:.6g} that {review.repair} implies"
        )
    return {
        "se_sqrt_n_rows": int(ses.size), "se_sqrt_n_observed": observed,
        "se_sqrt_n_expected": expected, "se_sqrt_n_relative_difference": difference,
    }


def _check_z_p(review: ReviewedRepair, streamed: Streamed) -> dict[str, object]:
    """Refuse a file whose |z| is not the z of its P beyond a few rows: then it is not a Z-score file."""
    compared, disagree = streamed.counts["z_p_rows_compared"], streamed.counts["z_p_rows_disagree"]
    if compared == 0:
        raise RepairError(f"{review.analysis_id}: no row has both a z and a P in (0, 1] to check the z against")
    differences = np.concatenate(streamed.variances)
    if disagree > Z_P_TOLERANCE * compared:
        raise RepairError(
            f"{review.analysis_id}: |z| differs from the z of P by more than {Z_P_DIFFERENCE:g} in {disagree} of "
            f"{compared} rows, more than {Z_P_TOLERANCE:g} of them: not a Z-score file"
        )
    return {"z_form": streamed.form,
            "z_p_max_difference": float(differences.max()) if differences.size else 0.0}


def _check_odds_ratios(review: ReviewedRepair, streamed: Streamed) -> dict[str, object]:
    """Refuse a file whose |beta| is not centred on 1, or whose |beta| is often near 0: its effects are not odds ratios."""
    ratios = np.concatenate(streamed.variances)
    if ratios.size == 0:
        raise RepairError(f"{review.analysis_id}: no row has an odds ratio to convert")
    centre = float(np.median(np.log(ratios)))
    if abs(centre) > OR_CENTRE_TOLERANCE:
        raise RepairError(
            f"{review.analysis_id}: the median |beta| is {math.exp(centre):.6g}, not centred on 1 "
            f"(|median ln|beta|| over {OR_CENTRE_TOLERANCE:g}): its effects are not odds ratios"
        )
    small = int((ratios < OR_SMALL_BETA).sum())
    if small > OR_SMALL_SHARE * ratios.size:
        raise RepairError(
            f"{review.analysis_id}: {small} of {ratios.size} |beta| are under {OR_SMALL_BETA:g} (more than "
            f"{OR_SMALL_SHARE:.0%}): an odds ratio is never near 0, so its effects are not odds ratios"
        )
    return {"median_abs_beta": float(np.median(ratios)), "abs_beta_under_0_1": small}


def _check_beta_z(review: ReviewedRepair, differences: np.ndarray, negative: int) -> dict[str, float | int]:
    """Refuse a file whose ``odds_ratio`` column could hold ratios: none negative, or beta/SE not P's z."""
    if not negative:
        raise RepairError(f"{review.analysis_id}: no value in odds_ratio is negative, so nothing shows they are betas")
    return _check_z_apart(review, differences, "the values are not betas on the SE's scale")


def _check_z_apart(review: ReviewedRepair, differences: np.ndarray, otherwise: str) -> dict[str, float | int]:
    """Refuse a file whose repaired |beta/SE| is not its P-value's |z| beyond a few rows."""
    if differences.size == 0:
        raise RepairError(f"{review.analysis_id}: no row has a value, a positive SE and a P-value to compare")
    observed = float((differences > BETA_Z_TOLERANCE).mean())
    if observed > BETA_Z_MAX_SHARE:
        raise RepairError(
            f"{review.analysis_id}: |beta/SE| is over {BETA_Z_TOLERANCE} from the P-value's |z| on {observed:.1%} "
            f"of rows, more than {BETA_Z_MAX_SHARE:.0%}, so {otherwise}"
        )
    return {"beta_z_rows": int(differences.size), "beta_z_share_apart": observed}


def _check_inverse_se(review: ReviewedRepair, streamed: Streamed) -> dict[str, float | int]:
    """Refuse a file unless enough rows' P-values tell 1/SE from SE, and say the column holds 1/SE."""
    differences = np.concatenate([np.empty(0), *streamed.variances])
    if differences.size < INVERSE_SE_MIN_COMPARED * streamed.counts["rows_scaled"]:
        raise RepairError(f"{review.analysis_id}: only {differences.size} of the {streamed.counts['rows_scaled']} rewritten "
                          f"rows have a beta and a P-value that tell 1/SE from SE, under {INVERSE_SE_MIN_COMPARED:.0%}")
    return _check_z_apart(review, differences, "the column does not hold 1/SE")


def _identity(review: ReviewedRepair) -> dict[str, object]:
    """What makes a finished copy this review's, apart from the source checksum.

    Everything the review supplies (its source file compared once resolved) and
    everything the repair derives from it before reading a row.
    """
    return {
        "source_file": str(review.source_file.resolve()), "repair": review.repair,
        "fault": REPAIRS[review.repair], "n_cases": review.n_cases, "n_controls": review.n_controls,
        "source": review.source, "reason": review.reason, "case_fraction": _case_fraction(review),
        "neff_expected": _neff_expected(review), "se_sqrt_n_expected": _se_sqrt_n_expected(review),
        "repair_tool_version": REPAIR_TOOL_VERSION,
    }


def _holds_extreme_number(path: Path) -> bool:
    """Whether the gzip file at ``path`` writes any number `_EXTREME_NUMBER` matches."""
    tail = b""
    with gzip.open(path, "rb") as text:
        while block := text.read(READ_BYTES):
            if _EXTREME_NUMBER.search(tail + block):
                return True
            tail = block[-16:]
    return False


def _text_sha256(path: Path) -> str:
    """The sha256 of the text a gzip file holds, whatever its members and compression."""
    digest = hashlib.sha256()
    with gzip.open(path, "rb") as text:
        while block := text.read(READ_BYTES):
            digest.update(block)
    return digest.hexdigest()


def _earlier_copy_unchanged(review: ReviewedRepair, output: Path, work: Path,
                            pool: Executor | None, in_flight: int, cancelled: threading.Event | None) -> bool:
    """Whether this version writes the text of an earlier ``se_from_p`` or ``inverse_se`` copy.

    An ``inverse_se`` copy is always made again, and held to this version's checks. For ``se_from_p``, only a beta within `NEAR_ZERO_EFFECT` of 0, or one whose derived SE is not finite
    and positive as a float32, is treated otherwise, and either is a number
    `_EXTREME_NUMBER` matches. A copy with none stands unread again; one with any is
    made again in ``work`` and its text compared (an earlier version compressed it
    otherwise), and the trial copy is removed.
    """
    if review.repair != "inverse_se" and not _holds_extreme_number(output):
        return True
    trial = work / f".{review.analysis_id}.version-check.h.tsv.gz"
    try:
        streamed = stream(review.source_file, trial, review.repair, math.nan, pool, in_flight, cancelled)
        if review.repair == "inverse_se":
            _check_inverse_se(review, streamed)
        return _text_sha256(trial) == _text_sha256(output)
    except RepairError as error:
        raise RepairError(f"{review.analysis_id}: {error}") from None
    finally:
        trial.unlink(missing_ok=True)


def _refuse_other(review: ReviewedRepair, record_path: Path, record: dict, expected: dict[str, object],
                  same_text: Callable[[], bool] | None = None) -> None:
    recorded = dict(record)
    if version_stands(review.repair, recorded.get("repair_tool_version"), same_text):
        recorded["repair_tool_version"] = REPAIR_TOOL_VERSION
    if isinstance(recorded.get("source_file"), str):
        recorded["source_file"] = str(Path(recorded["source_file"]).resolve())
    differs = [
        f"{name} {recorded.get(name)!r} there, {value!r} here"
        for name, value in expected.items() if recorded.get(name) != value
    ]
    if differs:
        raise RepairError(
            f"{review.analysis_id}: {record_path} records a copy made otherwise ({'; '.join(differs)}); "
            "remove it, or write to another directory, to repair again"
        )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as raw:
        while block := raw.read(READ_BYTES):
            digest.update(block)
    return digest.hexdigest()


def _completed_record(record_path: Path, output: Path) -> dict | None:
    if not record_path.exists():
        return None
    if not output.exists():
        raise RepairError(f"{record_path} records a copy, but {output} is missing")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    if record.get("output_sha256") != _sha256(output) or record.get("output_bytes") != output.stat().st_size:
        raise RepairError(f"{output} does not match its repair record {record_path}")
    return record


def stage(
    review: ReviewedRepair, out_dir: Path, work: Path, pool: Executor | None = None, in_flight: int = 2,
    cancelled: threading.Event | None = None,
) -> tuple[dict, Streamed | None]:
    """Write one reviewed repair and its record into ``work``, publishing nothing; never modify its source.

    A record already in ``out_dir`` -- finished earlier or by a concurrent run -- is
    this repair only if it names the same review, counts, derived constants, tool
    version (or one whose copies stand, `version_stands`) and source checksum, and
    the copy still has its recorded checksum; then it is the answer, nothing is
    repaired again and the summary is ``None``. Otherwise this fails and says what
    differs. Once ``cancelled`` is set the copy stops between bands.
    """
    source = review.source_file
    output = out_dir / f"{review.analysis_id}.h.tsv.gz"
    record_path = out_dir / f"{review.analysis_id}.repair.json"
    if source.resolve().parent == out_dir.resolve():
        raise RepairError(f"{review.analysis_id}: the output directory would overwrite the input")
    if not source.is_file():
        raise RepairError(f"{review.analysis_id}: source not found: {source}")
    if record_path.exists():
        recorded = json.loads(record_path.read_text(encoding="utf-8"))
        _refuse_other(review, record_path, recorded, {**_identity(review), "source_sha256": _sha256(source)},
                      lambda: _earlier_copy_unchanged(review, output, work, pool, in_flight, cancelled))
        completed = _completed_record(record_path, output)
        assert completed is not None
        return completed, None
    case_fraction = _case_fraction(review)
    factor = math.nan
    if review.repair == "linear_0_1":
        assert case_fraction is not None
        factor = 1 / (case_fraction * (1 - case_fraction))
    elif review.repair == "neff_z_to_log_or":
        factor = NEFF_FACTOR
    elif review.repair == "per_genotype_sd":
        factor = 1.0
    elif review.repair == "per_genotype_sd_standardised":
        assert case_fraction is not None
        factor = 1 / math.sqrt(case_fraction * (1 - case_fraction))
    elif review.repair == "per_genotype_sd_lmor":
        assert case_fraction is not None
        factor = math.sqrt(case_fraction * (1 - case_fraction))
    partial = work / output.name
    try:
        streamed = stream(source, partial, review.repair, factor, pool, in_flight, cancelled)
    except RepairError as error:
        raise RepairError(f"{review.analysis_id}: {error}") from None
    except RepairCancelled:
        raise RepairCancelled(f"{review.analysis_id}: interrupted; nothing published") from None
    except BrokenProcessPool:
        raise RepairError(f"{review.analysis_id}: a band worker died; nothing published") from None
    counts = streamed.counts
    if counts["rows_read"] != counts["rows_written"]:
        raise RepairError(f"{review.analysis_id}: the repaired row counts do not account for every input row")
    neff_record: dict[str, object] = {}
    if review.repair == "neff_z_to_log_or":
        neff_record = _check_neff(review, np.concatenate(streamed.variances))
    elif review.repair in ("per_genotype_sd_standardised", "per_genotype_sd_lmor"):
        neff_record = _check_se_sqrt_n(review, np.concatenate(streamed.variances))
    elif review.repair == "z_to_beta":
        neff_record = _check_z_p(review, streamed)
    elif review.repair == "or_to_log_or":
        neff_record = _check_odds_ratios(review, streamed)
    elif review.repair == "blank_chromosome_x" and not counts["rows_blanked_chromosome_x"]:
        raise RepairError(f"{review.analysis_id}: the source has no chromosome X row to blank")
    elif review.repair == "beta_in_odds_ratio":
        neff_record = _check_beta_z(review, np.concatenate([np.empty(0), *streamed.variances]),
                                    counts["rows_negative_in_ratio_column"])
    elif review.repair == "inverse_se":
        neff_record = _check_inverse_se(review, streamed)
    record = {
        "analysis_id": review.analysis_id,
        "fault": REPAIRS[review.repair], "repair": review.repair,
        "source": review.source, "reason": review.reason,
        "n_cases": review.n_cases, "n_controls": review.n_controls,
        "repair_tool": "manifest_generation.source_repair",
        "repair_tool_version": REPAIR_TOOL_VERSION,
        "source_file": str(source), "source_sha256": streamed.source_sha256,
        "output_file": str(output), "output_sha256": streamed.output_sha256,
        "output_bytes": partial.stat().st_size,
        **({"case_fraction": case_fraction} if case_fraction is not None else {}),
        **counts, **neff_record,
    }
    (work / record_path.name).write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return record, streamed


def publish(review: ReviewedRepair, out_dir: Path, work: Path, record: dict,
            cancelled: threading.Event | None = None) -> tuple[dict, bool]:
    """Move the copy and record `stage` left in ``work`` into ``out_dir``; whether they were the ones published.

    Only the process that runs the command calls this: a reader it starts stages, and
    publishes nothing, so stopping the command stops every copy. Unique staging keeps
    concurrent writers apart; only this short section is serialized, and a matching
    record is the copy's commit marker.
    """
    output = out_dir / f"{review.analysis_id}.h.tsv.gz"
    record_path = out_dir / f"{review.analysis_id}.repair.json"
    with (out_dir / f".{review.analysis_id}.repair.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        completed = _completed_record(record_path, output)
        if completed is not None:
            _refuse_other(review, record_path, completed, {**_identity(review), "source_sha256": record["source_sha256"]},
                          lambda: _text_sha256(output) == _text_sha256(work / output.name))
            return completed, False
        _stop_if(cancelled, review.analysis_id)
        with _uninterrupted():
            os.replace(work / output.name, output)
            os.replace(work / record_path.name, record_path)
        return record, True


def repair_with_summary(
    review: ReviewedRepair, out_dir: Path, pool: Executor | None = None, in_flight: int = 2,
    cancelled: threading.Event | None = None,
) -> tuple[dict, Streamed | None]:
    """Write and publish one reviewed repair and its record (`stage`, `publish`).

    The summary is ``None`` when an earlier copy was the answer. Once ``cancelled``
    is set the copy stops between bands and is not published.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    work: Path | None = None
    try:
        with _uninterrupted():
            work = Path(tempfile.mkdtemp(prefix=f".{review.analysis_id}.", dir=out_dir))
        record, streamed = stage(review, out_dir, work, pool, in_flight, cancelled)
        if streamed is None:
            return record, None
        record, published = publish(review, out_dir, work, record, cancelled)
        return record, streamed if published else None
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


def repair_file(review: ReviewedRepair, out_dir: Path, pool: Executor | None = None, in_flight: int = 2) -> dict:
    """Write one reviewed repair and its record, and return the record."""
    return repair_with_summary(review, out_dir, pool, in_flight)[0]


_START: object = None


def _keep_start(barrier: object) -> None:
    """Each worker's initializer: hold the barrier every worker meets before any band.

    A worker dies with the process that started it, and leaves an interrupt to it.
    """
    global _START
    _START = barrier
    _die_with_parent()


def _die_with_parent() -> None:
    """Exit as soon as the process that started this one ends, and leave an interrupt to it.

    A forkserver's server outlives the process that started it while any process it
    forked is alive, so neither it nor the kernel ends a worker whose reader died, or a
    reader of a command killed outright: each watches its own starter's sentinel. A
    terminal's interrupt reaches every process in its group; the command's own process
    answers it, and stops the rest.
    """
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    parent = multiprocessing.parent_process()
    if parent is None:
        return

    def watch() -> None:
        multiprocessing.connection.wait([parent.sentinel])
        os._exit(1)

    threading.Thread(target=watch, name="parent-watch", daemon=True).start()


def _started(_: int) -> int:
    _START.wait(120)  # type: ignore[attr-defined]
    return os.getpid()


def _forkserver() -> multiprocessing.context.BaseContext:
    """The forkserver context, its server preloading what this module imports, so a process it
    forks starts with numpy and the rest already imported rather than importing them itself. Not
    this module: run as ``-m``, a child runs it again as ``__mp_main__``, and would warn."""
    context = multiprocessing.get_context("forkserver")
    context.set_forkserver_preload(["numpy", "scipy.special", "ogstores.bundle"])
    return context


def start_pool(jobs: int) -> ProcessPoolExecutor:
    """A pool whose ``jobs`` processes have all started, imported and met at a barrier.

    Workers are spawned on demand, and one that is up early could otherwise take
    every band while the rest are still importing numpy. ``jobs`` tasks that each
    wait at a ``jobs``-party barrier can only all run on ``jobs`` distinct processes.
    """
    context = _forkserver()
    pool = ProcessPoolExecutor(jobs, mp_context=context, initializer=_keep_start,
                               initargs=(context.Barrier(jobs),))
    try:
        if len(set(pool.map(_started, range(jobs)))) != jobs:
            raise RepairError(f"fewer than {jobs} worker processes started")
    except BaseException:
        pool.shutdown(cancel_futures=True)
        raise
    return pool


def _summary(review: ReviewedRepair, record: dict, streamed: Streamed | None, began: float) -> dict[str, object]:
    summary: dict[str, object] = {"analysis_id": review.analysis_id, "reused": streamed is None,
                                  "reader_pid": os.getpid()}
    if streamed is not None:
        summary.update(
            rows=record["rows_read"], bands=streamed.bands, processes=len(streamed.pids),
            source_bytes_read=streamed.source_bytes, seconds=round(time.monotonic() - began, 2),
        )
    return summary


def _stage_alone(review: ReviewedRepair, out_dir: Path, work: Path, jobs: int, results: Connection) -> None:
    """A reader: stage one file's copy in ``work`` with ``jobs`` band workers of its own, and send its record.

    It publishes nothing: the command's own process does (`supervise`).
    """
    _die_with_parent()
    began = time.monotonic()
    try:
        pool = None if jobs == 1 else start_pool(jobs)
        try:
            record, streamed = stage(review, out_dir, work, pool, max(2, 2 * jobs))
        finally:
            if pool is not None:
                pool.shutdown(cancel_futures=True)
        results.send(("staged" if streamed is not None else "reused", record,
                      _summary(review, record, streamed, began)))
    except (RepairError, OSError, threading.BrokenBarrierError) as error:
        results.send(("failed", str(error) if isinstance(error, RepairError) else f"{review.analysis_id}: {error}",
                      None))


def supervise(reviews: Sequence[ReviewedRepair], out_dir: Path, files: int, jobs: int, on_result) -> list[dict]:
    """Repair ``reviews`` ``files`` at a time, each read by a process of its own with ``jobs`` band workers.

    Readers only stage; this process publishes each copy it is sent. A reader that dies
    fails the run at once, naming its file. However the run ends -- finished, failed,
    interrupted or terminated -- no reader is left running and no staging is left behind.
    """
    context = _forkserver()
    out_dir.mkdir(parents=True, exist_ok=True)
    queued = deque(reviews)
    running: dict[int, tuple[multiprocessing.process.BaseProcess, ReviewedRepair, Connection, Path]] = {}
    records: list[dict] = []
    try:
        while queued or running:
            while queued and len(running) < files:
                review = queued.popleft()
                with _uninterrupted():
                    work = Path(tempfile.mkdtemp(prefix=f".{review.analysis_id}.", dir=out_dir))
                    receive, send = context.Pipe(duplex=False)
                    reader = context.Process(target=_stage_alone, args=(review, out_dir, work, jobs, send),
                                             name=f"repair-source {review.analysis_id}")
                    try:
                        reader.start()
                    except BaseException:
                        shutil.rmtree(work, ignore_errors=True)
                        raise
                    finally:
                        send.close()
                    running[reader.sentinel] = (reader, review, receive, work)
            for sentinel in multiprocessing.connection.wait(list(running)):
                reader, review, receive, work = running[sentinel]  # type: ignore[index]
                try:
                    message = receive.recv() if receive.poll() else None
                except EOFError:  # it died before it sent anything
                    message = None
                reader.join()
                del running[sentinel]  # type: ignore[arg-type]
                receive.close()
                try:
                    if message is None:
                        code = reader.exitcode or 0
                        how = f"was killed by {signal.Signals(-code).name}" if code < 0 else f"exited with {code}"
                        raise RepairError(f"{review.analysis_id}: its reader (process {reader.pid}) {how}; "
                                          "nothing published")
                    kind, record, summary = message
                    if kind == "failed":
                        raise RepairError(record)
                    if kind == "staged":
                        record, published = publish(review, out_dir, work, record)
                        summary["reused"] = not published
                    records.append(on_result((record, summary)))
                finally:
                    shutil.rmtree(work, ignore_errors=True)
    finally:
        for reader, _, _, _ in running.values():
            reader.kill()
        for reader, _, receive, work in running.values():
            reader.join()
            receive.close()
            shutil.rmtree(work, ignore_errors=True)
    return records


class Terminated(KeyboardInterrupt):
    """SIGTERM to the command: stopped as an interrupt is."""


#: The signals held back while the command is in a section that must finish (`_uninterrupted`):
#: ``None`` outside one, else those that arrived in it.
_HELD: list[int] | None = None


def _stop(signum: int, frame: object) -> None:
    """The command's SIGINT and SIGTERM: stop at once, unless in a section that must finish."""
    if _HELD is not None:
        _HELD.append(signum)
        return
    raise Terminated if signum == signal.SIGTERM else KeyboardInterrupt


@contextlib.contextmanager
def _uninterrupted() -> Iterator[None]:
    """Hold SIGINT and SIGTERM until the section ends, then stop as the first one asks.

    Making a staging directory and recording it, so that it is removed however the run
    ends, and the two renames that publish a copy, are not cut in half by an interrupt
    (an interrupt that arrived while the command started a thread once left a staging
    directory behind). Without the command's own handlers (`main`) it holds nothing.
    """
    global _HELD
    if signal.getsignal(signal.SIGINT) is not _stop or _HELD is not None:
        yield
        return
    _HELD = []
    try:
        yield
    finally:
        held, _HELD = _HELD, None
    if held:
        _stop(held[0], None)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("reviewed", type=Path)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument(
        "--jobs", type=int, default=1,
        help="processes that repair bands of rows; one file in four of them is repaired at once",
    )
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    # Only the main thread may take a signal; a caller in another thread keeps the defaults.
    stopping = threading.current_thread() is threading.main_thread()
    previous = {signum: signal.signal(signum, _stop) for signum in (signal.SIGINT, signal.SIGTERM)} if stopping else {}
    try:
        reviews = read_reviewed(args.reviewed)
        files = max(1, min(len(reviews), args.jobs // 4))

        def printed(result: tuple[dict, dict[str, object]]) -> dict:
            print(json.dumps(result[1]), flush=True)
            return result[0]

        if files > 1:
            records = supervise(reviews, args.out_dir, files, args.jobs // files, printed)
        else:
            # One file at a time, in this thread: an interrupt stops it where it is, and its
            # staging goes as the stack unwinds.
            pool = None if args.jobs == 1 else start_pool(args.jobs)
            try:
                records = []
                for review in reviews:
                    began = time.monotonic()
                    record, streamed = repair_with_summary(review, args.out_dir, pool, max(2, 2 * args.jobs))
                    records.append(printed((record, _summary(review, record, streamed, began))))
            finally:
                if pool is not None:
                    pool.shutdown(cancel_futures=True)
    except KeyboardInterrupt as stop:
        how = "terminated" if isinstance(stop, Terminated) else "interrupted"
        print(f"repair-source: {how}; files not finished were not published", file=sys.stderr)
        return 143 if isinstance(stop, Terminated) else 130
    except (RepairError, OSError, BrokenProcessPool, threading.BrokenBarrierError) as error:
        print(f"repair-source: {error}", file=sys.stderr)
        return 2
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    print(f"repaired {len(records)} file(s); originals kept")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
