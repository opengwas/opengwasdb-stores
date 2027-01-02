"""Screen declared effect scales against the source's own numbers, before resolution.

Manifest Generation takes an Analysis's scale from its sample description: cases or
controls mean ``log_or``, anything else ``sd``. Nothing tests that. The resolver skips
phenotype-SD estimation for ``log_or``, and estimates an SD for any ``sd`` Analysis
whether or not its trait has one.

The test is the estimator's own quantity, the implied phenotype SD::

    s = median(SE * sqrt(2p(1-p) * N))        k = cases / (cases + controls)

    log odds                    s = 1 / sqrt(k(1-k)), so never below 2
    linear on a 0/1 outcome     s = sqrt(k(1-k)), so never above 0.5
    standardised                s = 1

All three assume effects per allele, whose SE follows ``1 / sqrt(2p(1-p))``: the slope of
log SE on log sqrt(2p(1-p)) is -1. A slope near 0 means the SE ignores the allele frequency,
as it does when effects are per standard deviation of *genotype* and every SE is the same. No
one factor corrects those: each variant takes its own ``1 / sqrt(2p(1-p))``. An SE that varies
but not with frequency is something else, and so is one its source rounded so coarsely that
beta / SE is imprecise: both are held, with no scale suggested.

With case counts the three are told apart, and a clear linear Analysis can be converted:
beta and SE times ``1 / (k(1-k))`` approximate log odds. Without them ``s`` can rule log
odds out (well below 2) but never in: BMI in kg/m2 has s = 4.7. So an ``sd`` Analysis is
only *held* for a person, on what its file or its trait says, never re-scaled here.

Every status is one of:

- ``pass``     nothing contradicts the declared scale;
- ``convert``  clearly linear on 0/1, or reviewed as such or as per genotype SD;
  ``multiply_by`` is the factor for beta and SE;
- ``hold``     contradicted or doubtful: a reviewer reads the paper;
- ``untested`` no usable rows, sample size or case counts. It is not a pass.

A second, whole-file test compares Top Hits by beta/SE with the source's own P. A variant
disagrees far when one passes 5e-8 and the other fails 5e-7. Five such variants, more than
5% of that side's hits, hold the Analysis. Rows below 0.005 MAF, without usable statistics,
or whose SE came from P are not compared. A declared ``joint_2df`` is skipped. The two
verdicts stay separate in ``scale_status`` and ``hits_status``; either hold sets ``status``
to ``hold`` without hiding the other reason.

A third check, in the same read, compares the file's own ``n`` with the recorded total
(:func:`check_file_n`, #647). The engine estimates the phenotype SD from the total alone, so a
wrong total mis-scales every effect, and a wrong ``n`` is stored as the per-variant N. It writes
``n_max``, ``n_typical``, the implied SD under the file's ``n`` (``implied_sd_file_n``, beside
``implied_sd`` under the total), ``n_status`` ``pass``, ``flag`` or ``untested`` with
``n_reason``, and ``n_fits``, the N whose SD fits the declared scale (``unclear`` when neither
or both do), since a mismatch alone does not say which is wrong. It is kept apart from ``status``: generation holds a new Analysis it flags until a
``sample_size_overrides`` or ``sample_size_column_exclusions`` row settles it.

A reviewed ``--decisions`` table (analysis_id, scale, source, reason) settles held and
untested scale verdicts in ``scale_status``. It cannot hide a hits hold, and it never rewrites
``measured_status``, the scale verdict the file itself gave: generation reads only that, and
admits an Analysis it does not pass only on a decision in the release's own current table
(ADR 0046 §9). The screen reads and writes files only.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import math
import re
import sys
from collections.abc import Iterable, Mapping
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from statistics import NormalDist, StatisticsError, linear_regression, median

import numpy as np
import pandas as pd
from pandas.api.types import is_numeric_dtype
from scipy.special import ndtri

from ogstores import record_files

#: Common rows an estimate is a median over, and the rows read looking for them. The
#: rows are the file's first, not a genome-wide sample.
EVIDENCE_ROWS = 50_000
MAX_ROWS = 3_000_000
MIN_ROWS = 100
MIN_MAF = 0.05
Z95 = 1.959963984540054
#: Below this |z|, an SE taken from a P-value is mostly rounding.
MIN_Z = 0.1
NORMAL = NormalDist()
SIGNIFICANT_P = 5e-8
FAR_P = 5e-7
Z_SIGNIFICANT = -NORMAL.inv_cdf(SIGNIFICANT_P / 2)
Z_FAR = -NORMAL.inv_cdf(FAR_P / 2)
MIN_HIT_DISAGREEMENTS = 5
MIN_HIT_DISAGREEMENT_FRACTION = 0.05
HITS_CHUNK_ROWS = 1_000_000

#: The GWAS-SSF per-variant sample size.
N_COLUMN = "n"
#: How far the file's largest ``n`` may fall below the recorded total, or its typical ``n`` rise
#: above it, before a person looks (#647). Set on the 970 planned and 3,317 published files of
#: OGS-00011: see ADR 0046 §9.
N_TOLERANCE = 0.05
#: A single-valued ``n`` this close to the total is the total, rounded or restated: its fit to
#: the SEs is not judged (it moves the implied SD by under 1%).
N_ONE_VALUE_MARGIN = 0.02
#: An SD in SD units within this of 1 fits the declared scale, for ``n_fits``.
N_FIT = 0.05
#: A file's ``n`` within this of the case count is the case count.
N_CASE_MATCH = 0.005

#: Measured SD over the SD log odds predicts. Above 1 is ordinary: imputation loss and
#: unequal case fractions across a meta-analysis both raise it.
LOG_ODDS_RATIO = (0.8, 1.7)
#: Measured SD over the SD a 0/1 linear model predicts, for an automatic conversion.
LINEAR_RATIO = (0.9, 1.1)
#: Log odds cannot give an SD below 2; the slack is for estimation error.
LOG_ODDS_MIN_SD = 1.9
#: A 0/1 outcome cannot give an SD above 0.5.
BINARY_MAX_SD = 0.505

#: The slope of log SE on log sqrt(2p(1-p)) is -1 for per-allele effects. Meta-analyses whose
#: N varies with frequency reach -0.4 and below; nothing per allele was seen above that.
FLAT_SLOPE = -0.2
SLOPE_BINS = 10
#: Per genotype SD, SEs are equal but for N and missingness: their median absolute deviation,
#: over their median. Seen up to 0.054 where they are, and from 0.33 where they are not.
EQUAL_SE = 0.1
#: The step an SE is rounded to, over the median SE. At 0.1 a z can be 5% off.
COARSE_STEP = 0.1
#: More distinct SEs than this are not a rounding's few values, and are not kept.
FEW_VALUES = 2_000
#: The factor a per-genotype-SD effect takes, variant by variant.
PER_VARIANT = "1/sqrt(2p(1-p))"

SCALES = ("log_or", "log_hazard", "sd", "linear_0_1", "standardised", "per_genotype_sd")

SURVIVAL = re.compile(r"surviv|\btime[- ]to\b|progression[- ]free|hazard", re.I)
#: A yes/no trait by its name. It is a prompt to look, so it may over-call.
YES_NO = re.compile(
    r"disease|disorder|syndrome|cancer|carcinoma|tumou?r|infection|diabetes|asthma|arthritis"
    r"|sclerosis|schizophren|depressi|dementia|stroke|infarct|failure|fibrillation"
    r"|hypertension|migraine|epilep|psoriasis|eczema|fracture|hernia|albuminuria|frozen shoulder"
    r"|-induced|response to|\bvs\.?\b|versus|\bever\b|status|seropositiv|family history"
    r"|hematopoiesis|mutation|abuse|neglect|identification|responded|several or more"
    r"|loneliness|risk taking|vegetarian|completion|balding|hypothyroid|cholesterol$"
    r"|sunburn|tanning|\bblond\b|\bbrown\b|\bsex\b|morning person|autoimmune",
    re.I,
)
#: A measured quantity, whatever disease its name also mentions.
QUANTITY = re.compile(
    r"\blevels?\b|volume|pressure|\bage (at|of)\b|\(age\b|score|concentration|thickness|ratio\b"
    r"|interaction|count|number of|\brate\b|years of|severity|index|liability|MTAG|continuous"
    r"|factor analysis|perturbation response",
    re.I,
)
DISEASE_TERM = re.compile(r"MONDO_|Orphanet_|DOID_")


class ScreenError(ValueError):
    """An input table or decision the screen cannot use."""


@dataclass(frozen=True)
class Evidence:
    """What one source file says about its scale, before any sample size."""

    rows: int
    se_scale: float  # median(SE * sqrt(2p(1-p)))
    ratio_columns: tuple[str, ...]  # populated odds, hazard or case-count columns
    se_slope: float = math.nan  # of log SE on log sqrt(2p(1-p)); -1 for per-allele effects
    se_deviation: float = math.nan  # median absolute deviation of SE, over its median
    se_step: float = math.nan  # smallest gap between reported SEs, over their median
    #: The file's own ``n`` (#647): rows that give one, its largest value, its median over the
    #: rows the SD is estimated from, whether it is one value throughout, and
    #: ``median(SE * sqrt(2p(1-p) * n))`` over those rows, the implied SD under the file's n.
    n_rows: int = 0
    n_max: float = math.nan
    n_typical: float = math.nan
    n_one_value: bool = False
    sd_file_n: float = math.nan


@dataclass(frozen=True)
class Screened:
    analysis_id: str
    declared_scale: str
    status: str
    likely_scale: str
    multiply_by: str
    implied_sd: str
    expected_sd: str
    case_fraction: str
    se_slope: str
    evidence_rows: int
    ratio_columns: str
    reason: str
    scale_status: str = ""
    hits_status: str = "untested"
    hits_comparable_rows: int | None = 0
    hits_beta_se: int | None = 0
    hits_p: int | None = 0
    hits_both: int | None = 0
    hits_disagree_beta_se: int | None = 0
    hits_disagree_p: int | None = 0
    #: The sha256 of the bytes the screen read, hashed as it read them: generation admits a new
    #: Analysis on a ``pass`` only for this file (``release_policy.effect_scale_screen``, ADR 0046 §9).
    checksum: str = ""
    #: The scale verdict as measured, which no ``--decisions`` row rewrites: generation goes by this,
    #: and a reviewed verdict counts only as a decision in the release's current table.
    measured_status: str = ""
    #: The file's ``n`` against the recorded total (#647), a verdict of its own: its largest and
    #: typical values, the implied SD under the file's per-variant n (``implied_sd`` is under the
    #: recorded total), and ``pass``, ``flag`` or ``untested`` with why. Generation holds a new
    #: Analysis the check flags until a reviewed row settles it.
    n_max: str = ""
    n_typical: str = ""
    implied_sd_file_n: str = ""
    n_status: str = "untested"
    n_reason: str = ""
    #: Which N gives an SD that fits the declared scale: ``file``, ``recorded``, or ``unclear`` where
    #: neither or both do, or the scale predicts no SD. It tells a reviewer which table settles a flag.
    n_fits: str = ""


@dataclass(frozen=True)
class HitsEvidence:
    """Whole-file significant-variant counts; a zero-row default is untested."""

    comparable_rows: int = 0
    beta_se: int = 0
    p: int = 0
    both: int = 0
    disagree_beta_se: int = 0
    disagree_p: int = 0


def _number(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        return math.nan


def _standard_error(row: Mapping[str, str]) -> float:
    """The row's SE, or the one its confidence interval, or its effect and P-value, imply."""
    se = _number(row.get("standard_error", ""))
    if se > 0:
        return se
    low, high = _number(row.get("ci_lower", "")), _number(row.get("ci_upper", ""))
    if 0 < low < high:
        return (math.log(high) - math.log(low)) / (2 * Z95)
    effect, ratio = _number(row.get("beta", "")), _number(row.get("odds_ratio", ""))
    if math.isnan(effect) and ratio > 0:
        effect = math.log(ratio)
    p_value = _number(row.get("p_value", ""))
    if effect and math.isfinite(effect) and 0 < p_value < 1:
        z = -NORMAL.inv_cdf(p_value / 2)
        if z >= MIN_Z:
            return abs(effect) / z
    return math.nan


_RATIO_COLUMN = re.compile(r"^(odds_ratio|hazard_ratio|n_?cases?|n_?(controls?|ctrls?))$", re.I)


def measure(path: Path, evidence_rows: int = EVIDENCE_ROWS, max_rows: int = MAX_ROWS) -> Evidence:
    """Read a GWAS-SSF file's main columns until ``evidence_rows`` common rows are found."""
    opener = gzip.open if path.suffix == ".gz" else open
    scales: list[float] = []
    points: list[tuple[float, float]] = []
    reported: set[float] = set()
    filled: dict[str, int] = {}
    read = 0
    with opener(path, "rt", encoding="utf-8", errors="replace") as handle:
        names = handle.readline().rstrip("\r\n").split("\t")
        ratio = [(i, name) for i, name in enumerate(names) if _RATIO_COLUMN.match(name)]
        for line in handle:
            if read >= max_rows or len(scales) >= evidence_rows:
                break
            read += 1
            cells = line.rstrip("\r\n").split("\t")
            for i, name in ratio:
                if i < len(cells) and _number(cells[i]) > 0:
                    filled[name] = filled.get(name, 0) + 1
            row = dict(zip(names, cells))
            p = _number(row.get("effect_allele_frequency", ""))
            if not MIN_MAF <= p <= 1 - MIN_MAF:
                continue
            se = _standard_error(row)
            if math.isfinite(se):
                spread = math.sqrt(2 * p * (1 - p))
                scales.append(se * spread)
                points.append((math.log(spread), math.log(se)))
                if len(reported) <= FEW_VALUES and _number(row.get("standard_error", "")) == se:
                    reported.add(se)
    columns = tuple(sorted(name for name, n in filled.items() if n > read / 2))
    if not scales:
        return Evidence(0, math.nan, columns)
    ses = [math.exp(log_se) for _, log_se in points]
    centre = median(ses)
    return Evidence(
        len(scales), median(scales), columns, _slope(points),
        median(abs(se - centre) for se in ses) / centre, _step(reported) / centre,
    )  # fmt: skip


def _numeric(frame: pd.DataFrame) -> pd.DataFrame:
    """Keep the CSV engine's direct numeric parse; coerce only irregular columns."""
    irregular = {
        name: pd.to_numeric(frame[name], errors="coerce")
        for name in frame.columns if not is_numeric_dtype(frame[name])
    }
    return frame.assign(**irregular) if irregular else frame


def _column(frame: pd.DataFrame, name: str) -> pd.Series:
    return frame[name] if name in frame else pd.Series(np.nan, index=frame.index, dtype=float)


def _scale_arrays(frame: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Frequency, SE and direct-SE arrays with exactly ``measure``'s fallbacks."""
    frequency = _column(frame, "effect_allele_frequency").to_numpy()
    direct = _column(frame, "standard_error").to_numpy()
    low, high = _column(frame, "ci_lower").to_numpy(), _column(frame, "ci_upper").to_numpy()
    beta, ratio = _column(frame, "beta").to_numpy(), _column(frame, "odds_ratio").to_numpy()
    effect = beta.copy()
    fallback = np.isnan(effect) & (ratio > 0)
    effect[fallback] = np.log(ratio[fallback])
    p = _column(frame, "p_value").to_numpy()
    se = np.where(direct > 0, direct, np.nan)
    from_ci = np.isnan(se) & (low > 0) & (low < high)
    se[from_ci] = (np.log(high[from_ci]) - np.log(low[from_ci])) / (2 * Z95)
    with np.errstate(invalid="ignore", divide="ignore"):
        from_p = np.isnan(se) & (effect != 0) & np.isfinite(effect) & (p > 0) & (p < 1)
        z = np.full(len(frame), np.nan)
        z[from_p] = -ndtri(p[from_p] / 2)
        from_p &= z >= MIN_Z
        se[from_p] = np.abs(effect[from_p]) / z[from_p]
    return frequency, se, direct


def _hits_counts(frame: pd.DataFrame) -> HitsEvidence:
    """Compare reported (or interval) precision with P, never an SE derived from P."""
    beta, ratio = _column(frame, "beta").to_numpy(), _column(frame, "odds_ratio").to_numpy()
    effect = beta.copy()
    from_ratio = np.isnan(effect) & (ratio > 0)
    effect[from_ratio] = np.log(ratio[from_ratio])
    se = np.where(_column(frame, "standard_error").to_numpy() > 0,
                  _column(frame, "standard_error").to_numpy(), np.nan)
    low, high = _column(frame, "ci_lower").to_numpy(), _column(frame, "ci_upper").to_numpy()
    finite_ci = np.isnan(se) & np.isfinite(low) & np.isfinite(high) & (low < high)
    linear = finite_ci & ~from_ratio & (low <= effect) & (effect <= high)
    log_scale = finite_ci & from_ratio & (low > 0) & (low <= ratio) & (ratio <= high)
    se[linear] = (high[linear] - low[linear]) / (2 * Z95)
    se[log_scale] = (np.log(high[log_scale]) - np.log(low[log_scale])) / (2 * Z95)
    p = _column(frame, "p_value").to_numpy()
    comparable = np.isfinite(effect) & np.isfinite(se) & (se > 0) & np.isfinite(p) & (p >= 0) & (p <= 1)
    if "effect_allele_frequency" in frame:
        frequency = frame["effect_allele_frequency"].to_numpy()
        maf = np.minimum(frequency, 1 - frequency)
        comparable &= np.isfinite(maf) & (maf >= 0.005)
    if not comparable.any():
        return HitsEvidence()
    with np.errstate(invalid="ignore", divide="ignore"):
        z = np.abs(effect[comparable] / se[comparable])
    p = p[comparable]
    by_z, by_p = z > Z_SIGNIFICANT, p < SIGNIFICANT_P
    return HitsEvidence(
        int(comparable.sum()), int(by_z.sum()), int(by_p.sum()), int((by_z & by_p).sum()),
        int((by_z & (p > FAR_P)).sum()), int((by_p & (z < Z_FAR)).sum()),
    )


def _add_hits(total: HitsEvidence, chunk: HitsEvidence) -> HitsEvidence:
    return HitsEvidence(*(getattr(total, f.name) + getattr(chunk, f.name) for f in fields(HitsEvidence)))


class _Hashing(io.RawIOBase):
    """A file's bytes, hashed as they are read, so the checksum costs no second pass."""

    def __init__(self, handle: io.BufferedReader) -> None:
        self.handle, self.digest = handle, hashlib.sha256()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        n = self.handle.readinto(buffer)
        self.digest.update(memoryview(buffer)[:n])
        return n

    def close(self) -> None:
        self.handle.close()
        super().close()

    def hexdigest(self) -> str:
        """The digest of the whole file: what the parse left unread is read here."""
        while chunk := self.handle.read(1 << 20):
            self.digest.update(chunk)
        return self.digest.hexdigest()


def measure_and_hits(path: Path) -> tuple[Evidence, HitsEvidence]:
    """Read a source once, gathering the existing scale evidence and whole-file hit counts."""
    evidence, hits, _ = measure_hits_and_checksum(path)
    return evidence, hits


def measure_hits_and_checksum(path: Path) -> tuple[Evidence, HitsEvidence, str]:
    """:func:`measure_and_hits`, with the sha256 of the file's bytes, hashed in the same read."""
    raw = _Hashing(open(path, "rb"))
    try:
        buffered = io.BufferedReader(raw, 1 << 20)
        source = gzip.GzipFile(fileobj=buffered) if Path(path).suffix == ".gz" else buffered
        evidence, hits = _measure(path, source)
        return evidence, hits, raw.hexdigest()
    finally:
        raw.close()


def _measure(path: Path, source) -> tuple[Evidence, HitsEvidence]:
    header = list(pd.read_csv(path, sep="\t", nrows=0).columns)
    wanted = {"beta", "standard_error", "p_value", "odds_ratio", "effect_allele_frequency",
              "ci_lower", "ci_upper"}
    n_name = sample_size_column(header, path)
    selected = [name for name in header
                if name.strip() in wanted or name == n_name or _RATIO_COLUMN.match(name)]
    normalized = [name.strip() for name in selected]
    repeated = sorted({name for name in normalized if normalized.count(name) > 1})
    if repeated:
        raise ScreenError(f"{path}: duplicate source column after trimming: {', '.join(repeated)}")
    scales: list[float] = []
    points: list[tuple[float, float]] = []
    reported: set[float] = set()
    filled: dict[str, int] = {}
    hits = HitsEvidence()
    sample = _FileN()
    read = 0
    scale_done = not selected
    for raw in pd.read_csv(source, sep="\t", usecols=selected, chunksize=HITS_CHUNK_ROWS, compression=None):
        raw.columns = [N_COLUMN if name == n_name else name.strip() for name in raw.columns]
        frame = _numeric(raw)
        hits = _add_hits(hits, _hits_counts(frame))
        sample.add(frame)
        if scale_done:
            continue
        frequency, se, direct = _scale_arrays(frame)
        usable = (frequency >= MIN_MAF) & (frequency <= 1 - MIN_MAF) & np.isfinite(se)
        remaining = EVIDENCE_ROWS - len(scales)
        take = len(frame)
        if int(usable.sum()) >= remaining:
            take = int(np.flatnonzero(usable)[remaining - 1]) + 1
        take = min(take, MAX_ROWS - read)
        if take < len(frame):
            frame = frame.iloc[:take]
            frequency, se, direct, usable = frequency[:take], se[:take], direct[:take], usable[:take]
        for name in (name for name in raw.columns if _RATIO_COLUMN.match(name)):
            count = int((frame[name] > 0).sum())
            if count:
                filled[name] = filled.get(name, 0) + count
        read += take
        spread = np.sqrt(2 * frequency[usable] * (1 - frequency[usable]))
        chosen_se = se[usable]
        if N_COLUMN in frame:
            sample.evidence(chosen_se * spread, frame[N_COLUMN].to_numpy()[usable])
        scales.extend((chosen_se * spread).tolist())
        points.extend(zip(np.log(spread).tolist(), np.log(chosen_se).tolist()))
        direct_reported = usable & (direct == se)
        for value in direct[direct_reported]:
            if len(reported) <= FEW_VALUES:
                reported.add(float(value))
        scale_done = len(scales) >= EVIDENCE_ROWS or read >= MAX_ROWS
    columns = tuple(sorted(name for name, n in filled.items() if n > read / 2))
    if not scales:
        return replace(Evidence(0, math.nan, columns), **sample.facts()), hits
    ses = [math.exp(log_se) for _, log_se in points]
    centre = median(ses)
    evidence = Evidence(
        len(scales), median(scales), columns, _slope(points),
        median(abs(se - centre) for se in ses) / centre, _step(reported) / centre, **sample.facts(),
    )
    return evidence, hits


#: The spellings of the per-variant N, as the engine reads them
#: (``opengwasdb.readers.effect_source._SAMPLE_SIZE_SPELLINGS``). Mirrored, not imported: a new engine
#: import is a coupling nobody decided on (docs/architecture/engine-imports-baseline.yaml), and a test
#: holds this rule to the engine's ``resolve_sample_size_column``.
N_SPELLINGS: tuple[str, ...] = ("n", "N")


def sample_size_column(header: list[str], path: Path | str = "") -> str | None:
    """The header cell the engine reads as the per-variant N, or ``None`` (#647 review).

    The engine's rule: an exact spelling of :data:`N_SPELLINGS`, surrounding whitespace ignored. Two
    cells naming it, or both spellings, cannot be read honestly and are refused.
    """
    found = [name for name in header if name.strip() in N_SPELLINGS]
    if len(found) > 1:
        raise ScreenError(f"{path}: more than one sample-size column ({', '.join(map(repr, found))}); the engine "
                          "refuses them, so set the file's n aside (sample_size_column_exclusions) or repair it")
    return found[0] if found else None


class _FileN:
    """The file's ``n`` column, gathered chunk by chunk in the screen's one read (#647)."""

    def __init__(self) -> None:
        self.rows, self.largest, self.first, self.varies = 0, -math.inf, math.nan, False
        # Every row's n, rounded to a whole number, as distinct values and their counts: the typical
        # n is the whole file's median, whether or not a row gives SD evidence (#647 review).
        self.distinct, self.counts = np.array([]), np.array([])
        self.scaled: list[np.ndarray] = []

    def add(self, frame: pd.DataFrame) -> None:
        if N_COLUMN not in frame:
            return
        n = frame[N_COLUMN].to_numpy(dtype=float)
        n = n[np.isfinite(n) & (n > 0)]
        if not n.size:
            return
        self.rows += n.size
        self.largest = max(self.largest, float(n.max()))
        if math.isnan(self.first):
            self.first = float(n[0])
        self.varies = self.varies or bool((n != self.first).any())
        values, counts = np.unique(np.rint(n), return_counts=True)
        self.distinct, inverse = np.unique(np.concatenate([self.distinct, values]), return_inverse=True)
        self.counts = np.bincount(inverse, weights=np.concatenate([self.counts, counts]))

    def evidence(self, se_scale: np.ndarray, n: np.ndarray) -> None:
        """The rows the SD is estimated from: each one's ``SE * sqrt(2p(1-p))`` and ``n``."""
        n = n.astype(float)
        keep = np.isfinite(n) & (n > 0)
        self.scaled.append(se_scale[keep] * np.sqrt(n[keep]))

    def facts(self) -> dict:
        if not self.rows:
            return {}
        scaled = np.concatenate(self.scaled) if self.scaled else np.array([])
        middle = int(np.searchsorted(np.cumsum(self.counts), self.counts.sum() / 2))
        return dict(
            n_rows=self.rows, n_max=self.largest, n_one_value=not self.varies,
            n_typical=float(self.distinct[middle]),
            sd_file_n=float(np.median(scaled)) if scaled.size else math.nan,
        )


def _step(reported: set[float]) -> float:
    """The smallest gap between the SEs a source writes, where it writes only a few values."""
    values = sorted(reported)
    if not 2 <= len(values) <= FEW_VALUES:
        return math.nan
    return min(high - low for low, high in zip(values, values[1:]))


def _slope(points: list[tuple[float, float]]) -> float:
    """The slope of log SE on log sqrt(2p(1-p)) through the medians of equal-count bins, so a
    minority of variants with a different N or a failed fit does not set it."""
    points = sorted(points)
    size = len(points) // SLOPE_BINS
    if size < 5:
        return math.nan
    bins = [points[i * size : (i + 1) * size] for i in range(SLOPE_BINS)]
    x, y = ([median(point[axis] for point in part) for part in bins] for axis in (0, 1))
    try:
        return linear_regression(x, y).slope
    except StatisticsError:  # one frequency throughout: a placeholder, which shows nothing
        return math.nan


def _format(value: float) -> str:
    return f"{value:.6g}" if math.isfinite(value) else ""


def judge(row: Mapping[str, str], evidence: Evidence) -> Screened:
    """The screen's verdict on one Analysis: its scale's, and its file's ``n`` against its total."""
    return replace(_judge_scale(row, evidence), **check_file_n(row, evidence))


def check_file_n(row: Mapping[str, str], evidence: Evidence) -> dict[str, str]:
    """The file's ``n`` against the recorded total (#647), and the implied SD under each.

    The engine estimates the phenotype SD from the recorded total, whatever the file's ``n``
    says, so a wrong total mis-scales every effect: an MZ twin study that records 30,717 people
    where its file counts 13,150 pairs is stored about 1.5 times too small. A file's own ``n``
    can be wrong too (one value for a different sample, or the case count), and is then stored
    as the per-variant N. Either is flagged for a person, who records which is right:

    - the file's ``n`` is the case count (its largest or typical value within
      :data:`N_CASE_MATCH` of ``n_cases``);
    - it is one value throughout, more than :data:`N_ONE_VALUE_MARGIN` from the total, and the
      implied SD under it is further from the scale's own (log odds' ``1/sqrt(k(1-k))``, or 1 for
      a unit of SDs) than the SD under the total is;
    - its largest value is below the total, or its typical value above it, by more than
      :data:`N_TOLERANCE`. A largest value above the total is not enough: a meta-analysis's
      variants from extra cohorts reach well past it (GCST002216's Metabochip rows, twice it).
    """
    if not evidence.n_rows:
        return dict(n_status="untested", n_reason="the file has no n column")
    total = _number(row.get("sample_size") or "")
    facts = dict(n_max=_format(evidence.n_max), n_typical=_format(evidence.n_typical),
                 implied_sd_file_n=_format(evidence.sd_file_n))
    if not total > 0:
        return facts | dict(n_status="untested", n_reason="no recorded sample size to compare")
    fits = _n_fits(row, evidence.se_scale * math.sqrt(total), evidence.sd_file_n)
    facts["n_fits"] = fits
    reasons: list[str] = []
    cases = _number(row.get("n_cases") or "")
    if cases > 0 and any(abs(value / cases - 1) <= N_CASE_MATCH for value in (evidence.n_max, evidence.n_typical)):
        reasons.append(f"the file's n ({evidence.n_max:g} at most) is the case count {cases:g}")
    expected = _expected_sd(row)
    if evidence.n_one_value and abs(evidence.n_max / total - 1) > N_ONE_VALUE_MARGIN and math.isfinite(expected) \
            and math.isfinite(evidence.se_scale):
        under_total, under_file = evidence.se_scale * math.sqrt(total), evidence.se_scale * math.sqrt(evidence.n_max)
        if abs(math.log(under_file / expected)) > abs(math.log(under_total / expected)):
            reasons.append(
                f"the file's n is one value, {evidence.n_max:g}, which fits the SEs worse than the recorded "
                f"total: implied SD {under_file:.3g} under it, {under_total:.3g} under {total:g}, {expected:.3g} expected"
            )
    if evidence.n_max < total * (1 - N_TOLERANCE):
        reasons.append(f"the file's largest n, {evidence.n_max:g}, is below the recorded total {total:g} "
                       f"by more than {N_TOLERANCE:.0%}")
    if evidence.n_typical > total * (1 + N_TOLERANCE):
        reasons.append(f"the file's typical n, {evidence.n_typical:g}, is above the recorded total {total:g} "
                       f"by more than {N_TOLERANCE:.0%}")
    if reasons:
        reasons.append({"file": "the file's n gives an SD that fits the declared scale, and the recorded total does not",
                        "recorded": "the recorded total gives an SD that fits the declared scale, and the file's n does not",
                        "unclear": "neither N, or both, give an SD that fits the declared scale"}[fits])
    return facts | dict(n_status="flag" if reasons else "pass", n_reason="; ".join(reasons))


def _n_fits(row: Mapping[str, str], under_total: float, under_file: float) -> str:
    """``file`` or ``recorded``: the one N whose implied SD fits the declared scale; else ``unclear``.

    Log odds fit as the scale verdict does (:data:`LOG_ODDS_RATIO` of ``1/sqrt(k(1-k))``); SD units
    within :data:`N_FIT` of 1. A trait in its own units predicts no SD, so it is ``unclear``. Set on
    the 155 published studies the data session judged by hand (#647): 140 agree, none the other way.
    """
    cases, controls = _number(row.get("n_cases") or ""), _number(row.get("n_controls") or "")
    if row.get("stored_effect_scale") == "log_or" and cases > 0 and controls > 0:
        k = cases / (cases + controls)
        fit = lambda sd: LOG_ODDS_RATIO[0] <= sd * math.sqrt(k * (1 - k)) <= LOG_ODDS_RATIO[1]  # noqa: E731
    elif row.get("stored_effect_scale") == "sd":
        fit = lambda sd: abs(math.log(sd)) <= math.log(1 + N_FIT)  # noqa: E731
    else:
        return "unclear"
    ok = [math.isfinite(sd) and sd > 0 and fit(sd) for sd in (under_file, under_total)]
    return "file" if ok == [True, False] else "recorded" if ok == [False, True] else "unclear"


def _expected_sd(row: Mapping[str, str]) -> float:
    """The implied SD the declared scale predicts, where it predicts one; else NaN."""
    cases, controls = _number(row.get("n_cases") or ""), _number(row.get("n_controls") or "")
    if row.get("stored_effect_scale") == "log_or" and cases > 0 and controls > 0:
        k = cases / (cases + controls)
        return 1 / math.sqrt(k * (1 - k))
    if row.get("stored_effect_scale") == "sd" and (row.get("original_effect_scale") or "") == "sd":
        return 1.0
    return math.nan


def _judge_scale(row: Mapping[str, str], evidence: Evidence) -> Screened:
    """The screen's verdict on one Analysis's declared scale."""
    declared = row["stored_effect_scale"]
    n, cases, controls = (
        _number(row.get(name) or "") for name in ("sample_size", "n_cases", "n_controls")
    )
    counted = cases > 0 and controls > 0
    if declared == "log_or" and counted:
        n = cases + controls  # k and N must describe the same people
    k = cases / (cases + controls) if counted else math.nan
    spread = k * (1 - k)
    sd = evidence.se_scale * math.sqrt(n) if n > 0 else math.nan
    ratios = evidence.ratio_columns

    def verdict(status: str, likely: str, reason: str, *, factor=math.nan, expected=math.nan):
        return Screened(
            row["analysis_id"], declared, status, likely, _format(factor), _format(sd),
            _format(expected), _format(k), _format(evidence.se_slope), evidence.rows, ";".join(ratios), reason,
        )  # fmt: skip

    if evidence.rows < MIN_ROWS or not sd > 0:
        why = "sample size" if evidence.rows >= MIN_ROWS else "common row with a frequency and an effect"
        return verdict("untested", "unknown", f"no usable {why}")

    if evidence.se_step > COARSE_STEP:
        return verdict(
            "hold", "unknown",
            f"SE is rounded to steps of {evidence.se_step:.0%} of its median, so beta/SE is imprecise",
        )  # fmt: skip
    if evidence.se_slope > FLAT_SLOPE:
        equal = evidence.se_deviation <= EQUAL_SE
        return verdict(
            "hold", "per_genotype_sd" if equal else "unknown",
            f"SE does not fall with allele frequency (slope {evidence.se_slope:.2f}, not -1)"
            + ("" if equal else ", and varies otherwise"),
        )  # fmt: skip

    if declared == "log_or":
        if not counted:
            return verdict("untested", "unknown", "no case and control counts")
        expected = 1 / math.sqrt(spread)
        against_log, against_linear = sd / expected, sd / math.sqrt(spread)
        if LOG_ODDS_RATIO[0] <= against_log <= LOG_ODDS_RATIO[1]:
            return verdict("pass", "log_or", "implied SD fits log odds", expected=expected)
        if LINEAR_RATIO[0] <= against_linear <= LINEAR_RATIO[1]:
            return verdict(
                "convert", "linear_0_1", "implied SD is sqrt(k(1-k)): a linear model on 0/1",
                factor=1 / spread, expected=expected,
            )  # fmt: skip
        size = "small" if against_log < 1 else "large"
        likely = "standardised" if against_log < 0.6 and 0.9 <= sd <= 1.1 else "unknown"
        return verdict(
            "hold", likely, f"SE too {size} for log odds: {against_log:.3g} of expected",
            expected=expected,
        )  # fmt: skip

    if declared != "sd":
        return verdict("untested", "unknown", f"no test for a {declared} scale")

    trait = row.get("trait") or ""
    if "hazard_ratio" in ratios or SURVIVAL.search(trait):
        return verdict("hold", "log_hazard", "survival or time to event")
    if ratios and sd >= LOG_ODDS_MIN_SD:
        return verdict("hold", "log_or", "the file has odds ratios or case counts")
    yes_no = YES_NO.search(trait) or DISEASE_TERM.search(row.get("trait_uri") or "")
    if yes_no and not QUANTITY.search(trait):
        if sd >= LOG_ODDS_MIN_SD:
            return verdict("hold", "log_or", "a yes/no trait, and the implied SD allows log odds")
        if sd <= BINARY_MAX_SD:
            return verdict("hold", "linear_0_1", "a yes/no trait, and the implied SD fits 0/1")
    return verdict("pass", "sd", "nothing suggests a yes/no or survival trait")


def read_table(path: Path, required: Iterable[str]) -> list[dict[str, str]]:
    with record_files.open_text(path) as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        missing = [name for name in required if name not in (reader.fieldnames or ())]
        if missing:
            raise ScreenError(f"{path}: missing column(s) {', '.join(missing)}")
        rows = list(reader)
    ids = [row["analysis_id"] for row in rows]
    repeated = sorted({i for i in ids if ids.count(i) > 1}) if len(set(ids)) < len(ids) else []
    if repeated:
        raise ScreenError(f"{path}: repeated analysis_id {', '.join(repeated[:5])}")
    return rows


def _hits_reason(hits: HitsEvidence) -> str:
    return (
        f"hits disagree far: {hits.disagree_beta_se} past by beta/SE only "
        f"({hits.disagree_beta_se}/{hits.beta_se}); {hits.disagree_p} past by P only "
        f"({hits.disagree_p}/{hits.p})"
    )


def _combined_status(scale_status: str, hits_status: str) -> str:
    return "hold" if hits_status == "hold" else scale_status


def with_hits(result: Screened, hits: HitsEvidence | None) -> Screened:
    """Keep the scale verdict and the significant-variant verdict visible independently."""
    scale_status = result.scale_status or result.status
    result = replace(result, measured_status=result.measured_status or scale_status)
    if hits is None:
        return Screened(**{**asdict(result), "scale_status": scale_status, "hits_status": "skipped",
                           "status": _combined_status(scale_status, "skipped"),
                           "hits_comparable_rows": None, "hits_beta_se": None, "hits_p": None,
                           "hits_both": None, "hits_disagree_beta_se": None, "hits_disagree_p": None,
                           "reason": result.reason + "; hits not compared: declared joint_2df"})
    disagree_z = hits.disagree_beta_se >= MIN_HIT_DISAGREEMENTS and (
        hits.disagree_beta_se > MIN_HIT_DISAGREEMENT_FRACTION * hits.beta_se
    )
    disagree_p = hits.disagree_p >= MIN_HIT_DISAGREEMENTS and (
        hits.disagree_p > MIN_HIT_DISAGREEMENT_FRACTION * hits.p
    )
    hits_status = "untested" if hits.comparable_rows == 0 else "hold" if disagree_z or disagree_p else "pass"
    reason = result.reason + ("; " + _hits_reason(hits) if hits_status == "hold" else "")
    return Screened(**{
        **asdict(result), "scale_status": scale_status, "hits_status": hits_status,
        "status": _combined_status(scale_status, hits_status), "reason": reason,
        "hits_comparable_rows": hits.comparable_rows, "hits_beta_se": hits.beta_se, "hits_p": hits.p,
        "hits_both": hits.both, "hits_disagree_beta_se": hits.disagree_beta_se,
        "hits_disagree_p": hits.disagree_p,
    })


def apply_decision(result: Screened, decision: Mapping[str, str] | None) -> Screened:
    """A reviewed decision settles a held or untested Analysis; it cannot hide a conversion."""
    if decision is None:
        return result
    result = replace(result, measured_status=result.measured_status or result.scale_status or result.status)
    scale, source = decision["scale"], decision["source"].strip()
    if scale not in SCALES or not source or not decision["reason"].strip():
        raise ScreenError(
            f"{result.analysis_id}: a decision needs a scale ({', '.join(SCALES)}), a source and a reason"
        )
    # The release's `effect_scale_decisions` table names the scale the Analysis is built on and
    # the repair that puts its source there (ADR 0046 §9); a source still to be repaired is on
    # the repair's own scale.
    repair = (decision.get("repair") or "").strip()
    if repair in ("linear_0_1", "per_genotype_sd"):
        scale = repair
    factor, status = "", "pass"
    if repair == "neff_z_to_log_or":
        factor, status = "2", "convert"

    def case_fraction(name: str) -> float:
        k = _number(result.case_fraction)
        cases, controls = _number(decision.get("n_cases") or ""), _number(decision.get("n_controls") or "")
        if cases > 0 and controls > 0:
            k = cases / (cases + controls)
        if not 0 < k < 1:
            raise ScreenError(f"{result.analysis_id}: {name} needs case and control counts")
        return k

    if repair in ("per_genotype_sd_standardised", "per_genotype_sd_lmor"):
        # Per SD of genotype, and beside 1/sqrt(2p(1-p)) a factor of the case fraction: 1/sqrt(k(1-k))
        # where the phenotype was standardised too, sqrt(k(1-k)) where that went through a
        # log-odds conversion meant for per-allele effects (ADR 0046 §9).
        k = case_fraction(repair)
        root = math.sqrt(k * (1 - k))
        scale = "per_genotype_sd"
        factor = f"{_format(1 / root if repair == 'per_genotype_sd_standardised' else root)}/sqrt(2p(1-p))"
        status = "convert"
    elif scale == "linear_0_1":
        k = case_fraction("linear_0_1")
        factor, status = _format(1 / (k * (1 - k))), "convert"
    elif scale == "per_genotype_sd":
        factor, status = PER_VARIANT, "convert"
    elif repair == "z_to_beta":
        # A Z-score made per SD of the trait by each row's frequency and n (ADR 0046 §9).
        scale, factor, status = "z_score", "z/sqrt(2p(1-p)(n+z^2))", "convert"
    elif repair == "or_to_log_or":
        scale, factor, status = "odds_ratio", "sign(beta) ln|beta|", "convert"
    reason = f"reviewed: {decision['reason'].strip()} ({source})"
    if result.hits_status == "hold":
        hits = HitsEvidence(
            result.hits_comparable_rows or 0, result.hits_beta_se or 0, result.hits_p or 0,
            result.hits_both or 0, result.hits_disagree_beta_se or 0, result.hits_disagree_p or 0,
        )
        reason += "; " + _hits_reason(hits)
    return Screened(**{
        **asdict(result), "status": _combined_status(status, result.hits_status),
        "scale_status": status, "likely_scale": scale, "multiply_by": factor, "reason": reason,
    })


def apply_hits_decision(result: Screened, decision: Mapping[str, str] | None) -> Screened:
    """Settle a reviewed hits hold while preserving its counts and the scale verdict."""
    if decision is None:
        return result
    source, reason = decision["source"].strip(), decision["reason"].strip()
    if not source or not reason:
        raise ScreenError(f"{result.analysis_id}: a hits decision needs a source and a reason")
    if result.hits_status != "hold":
        raise ScreenError(f"{result.analysis_id}: a hits decision was given without a hits hold")
    scale_status = result.scale_status or result.status
    return Screened(**{
        **asdict(result), "hits_status": "pass", "status": _combined_status(scale_status, "pass"),
        "scale_status": scale_status,
        "reason": result.reason + f"; hits reviewed: {reason} ({source})",
    })


def screen(row: Mapping[str, str]) -> Screened:
    evidence, hits, checksum = measure_hits_and_checksum(Path(row["source_file"]))
    result = judge(row, evidence)
    result = with_hits(result, None if row.get("p_value_test") == "joint_2df" else hits)
    return Screened(**{**asdict(result), "checksum": checksum})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("analyses", type=Path, help="TSV: analysis_id, source_file, trait, "
                        "stored_effect_scale, sample_size, n_cases, n_controls[, trait_uri, p_value_test]")  # fmt: skip
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--decisions", type=Path, help="reviewed TSV: analysis_id, scale, source, reason")
    parser.add_argument("--hits-decisions", type=Path,
                        help="reviewed TSV settling hits holds: analysis_id, source, reason")
    parser.add_argument("--jobs", type=int, default=8)
    args = parser.parse_args(argv)
    try:
        rows = read_table(args.analyses, ("analysis_id", "source_file", "trait", "stored_effect_scale",
                                          "sample_size", "n_cases", "n_controls"))  # fmt: skip
        decided = {
            row["analysis_id"]: row
            for row in (
                read_table(args.decisions, ("analysis_id", "scale", "source", "reason"))
                if args.decisions
                else ()
            )
        }
        hits_decided = {
            row["analysis_id"]: row
            for row in (read_table(args.hits_decisions, ("analysis_id", "source", "reason"))
                        if args.hits_decisions else ())
        }
        ids = {row["analysis_id"] for row in rows}
        for label, table in (("scale", decided), ("hits", hits_decided)):
            unknown = sorted(set(table) - ids)
            if unknown:
                raise ScreenError(f"{label} decisions for Analyses not screened: {', '.join(unknown[:5])}")
        with ProcessPoolExecutor(args.jobs) as pool:
            results = [
                apply_hits_decision(
                    apply_decision(result, decided.get(result.analysis_id)),
                    hits_decided.get(result.analysis_id),
                )
                for result in pool.map(screen, rows, chunksize=4)
            ]
    except (ScreenError, OSError) as error:
        print(f"effect-scale-screen: {error}", file=sys.stderr)
        return 2
    partial = args.out.with_name(args.out.name + ".partial")
    with open(partial, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, [f.name for f in fields(Screened)], delimiter="\t", lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(asdict(result) for result in results)
    partial.replace(args.out)
    counts: dict[str, int] = {}
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
    print(", ".join(f"{status} {n}" for status, n in sorted(counts.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
