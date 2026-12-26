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

With case counts the three are told apart, and a clear linear Analysis can be converted:
beta and SE times ``1 / (k(1-k))`` approximate log odds. Without them ``s`` can rule log
odds out (well below 2) but never in: BMI in kg/m2 has s = 4.7. So an ``sd`` Analysis is
only *held* for a person, on what its file or its trait says, never re-scaled here.

Every status is one of:

- ``pass``     nothing contradicts the declared scale;
- ``convert``  clearly linear on 0/1; ``multiply_by`` is the factor for beta and SE;
- ``hold``     contradicted or doubtful: a reviewer reads the paper;
- ``untested`` no usable rows, sample size or case counts. It is not a pass.

A reviewed ``--decisions`` table (analysis_id, scale, source, reason) settles held and
untested Analyses. The screen reads and writes files only.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import math
import re
import sys
from collections.abc import Iterable, Mapping
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from statistics import NormalDist, median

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

#: Measured SD over the SD log odds predicts. Above 1 is ordinary: imputation loss and
#: unequal case fractions across a meta-analysis both raise it.
LOG_ODDS_RATIO = (0.8, 1.7)
#: Measured SD over the SD a 0/1 linear model predicts, for an automatic conversion.
LINEAR_RATIO = (0.9, 1.1)
#: Log odds cannot give an SD below 2; the slack is for estimation error.
LOG_ODDS_MIN_SD = 1.9
#: A 0/1 outcome cannot give an SD above 0.5.
BINARY_MAX_SD = 0.505

SCALES = ("log_or", "log_hazard", "sd", "linear_0_1", "standardised")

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
    evidence_rows: int
    ratio_columns: str
    reason: str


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
                scales.append(se * math.sqrt(2 * p * (1 - p)))
    columns = tuple(sorted(name for name, n in filled.items() if n > read / 2))
    return Evidence(len(scales), median(scales) if scales else math.nan, columns)


def _format(value: float) -> str:
    return f"{value:.6g}" if math.isfinite(value) else ""


def judge(row: Mapping[str, str], evidence: Evidence) -> Screened:
    """The screen's verdict on one Analysis."""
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
            _format(expected), _format(k), evidence.rows, ";".join(ratios), reason,
        )  # fmt: skip

    if evidence.rows < MIN_ROWS or not sd > 0:
        why = "sample size" if evidence.rows >= MIN_ROWS else "common row with a frequency and an effect"
        return verdict("untested", "unknown", f"no usable {why}")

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
    with open(path, newline="", encoding="utf-8") as handle:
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


def apply_decision(result: Screened, decision: Mapping[str, str] | None) -> Screened:
    """A reviewed decision settles a held or untested Analysis; it cannot hide a conversion."""
    if decision is None:
        return result
    scale, source = decision["scale"], decision["source"].strip()
    if scale not in SCALES or not source or not decision["reason"].strip():
        raise ScreenError(
            f"{result.analysis_id}: a decision needs a scale ({', '.join(SCALES)}), a source and a reason"
        )
    factor, status = "", "pass"
    if scale == "linear_0_1":
        k = _number(result.case_fraction)
        if not 0 < k < 1:
            raise ScreenError(f"{result.analysis_id}: linear_0_1 needs case and control counts")
        factor, status = _format(1 / (k * (1 - k))), "convert"
    return Screened(
        **{
            **asdict(result), "status": status, "likely_scale": scale, "multiply_by": factor,
            "reason": f"reviewed: {decision['reason'].strip()} ({source})",
        }
    )  # fmt: skip


def screen(row: Mapping[str, str]) -> Screened:
    return judge(row, measure(Path(row["source_file"])))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("analyses", type=Path, help="TSV: analysis_id, source_file, trait, "
                        "stored_effect_scale, sample_size, n_cases, n_controls[, trait_uri]")  # fmt: skip
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--decisions", type=Path, help="reviewed TSV: analysis_id, scale, source, reason")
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
        unknown = sorted(set(decided) - {row["analysis_id"] for row in rows})
        if unknown:
            raise ScreenError(f"decisions for Analyses not screened: {', '.join(unknown[:5])}")
        with ProcessPoolExecutor(args.jobs) as pool:
            results = [
                apply_decision(result, decided.get(result.analysis_id))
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
