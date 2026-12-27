"""Write OGS-00009's reviewed effect-scale tables from the review's evidence (#643).

    python3 -m manifest_generation.providers.ukb_b.build_rescale_table --evidence <dir> [--showcase <dir>]

`<dir>` holds the review's three files: `rescale-ogs-00009-DRAFT.tsv` (the 1,846 binary
traits as `linear_0_1`), `ukbb-quantitative.tsv` (the 668 traits without cases, with
OpenGWAS's `category` and UK Biobank field) and `ukbb-ordered-list.tsv` (the 397
ordered traits `--plan` accepted). `--showcase` is a directory with UK Biobank
Showcase's public schema 1 (data fields) and schema 5 (integer encodings), as
`schema1.tsv` and `schema5.tsv`; without it, the review's `showcase-fields.tsv` is read.

Writes, in `resources/generators/ukb-b/effect-scale-review/`: `rescale-ogs-00009.tsv`, the table `opengwasdb
rescale-effects` reads; `unchanged-ogs-00009.tsv`, the traits left as they are, with
why; and `showcase-fields.tsv`, each field's Showcase type, unit and coding. Every
unit is taken from the Showcase, never from the numbers. See that directory's README.md.
"""

from __future__ import annotations

import argparse
import csv
import re
from pathlib import Path

from manifest_generation import REPO_ROOT

#: Where the review's tables are kept, beside OGS-00009's generator inputs.
HERE = REPO_ROOT / "resources" / "generators" / "ukb-b" / "effect-scale-review"
TABLE_COLUMNS = ("analysis_id", "basis", "stored_effect_scale", "n_cases", "n_controls", "source", "reason",
                 "source_unit")
SOURCE = "GWAS-VCF, MRC-IEU UK Biobank pipeline (BOLT-LMM)"
VALUE_TYPES = {"11": "Integer", "21": "Categorical single", "22": "Categorical multiple", "31": "Continuous"}
#: Showcase encodings whose codes are a number of the field's unit (Oxford WebQ: "1", "2", "3+", "half").
COUNT_ENCODINGS = {"100001", "100002", "100003", "100004", "100005", "100006", "100007", "100016", "100017"}
#: The titles of Integer fields with no Showcase unit that count something.
COUNTS = re.compile(r"^(number of|lifetime number of|reported occurrences of)", re.IGNORECASE)
#: The engine refuses a unit that says the trait was standardised (`effect_rescale._SAYS_STANDARDISED`).
SAYS_STANDARDISED = re.compile(
    r"\bs\.?d\.?s?\b|standard[\s_-]*deviation|standardi[sz]|z[\s_-]*score|\brank|normali[sz]"
    r"|inverse[\s_-]*normal", re.IGNORECASE)
#: Why an ordered trait the owner's decision covers is left as it is: the engine's refusal at `--plan`.
LEFT_ORDERED = {
    "ukb-b-3291": "implied SD 165.7 has dispersion 0.5539 at --plan (opengwasdb 0.47.0), past the build's absolute "
                  "bound of 0.5 though 0.3% of the SD: divide_sd refuses it; left as published, mislabelled, and "
                  "named in the erratum",
}
LEFT_NEAR_ONE = ("implied SD within 5% of 1: divide_sd refuses, as dividing would move the SE by under 5%; its "
                 "effect per code is within 5% of per SD, and it is left as published")
CONTINUOUS = ("Continuous in PHESANT, so inverse-rank normalised before BOLT-LMM: SD units are right (owner, 27 "
              "December 2026: the 256 continuous traits are untouched)")


def read(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return [{k: (v or "") for k, v in row.items()} for row in csv.DictReader(handle, delimiter="\t",
                                                                                   quoting=csv.QUOTE_NONE)]


def write(path: Path, columns: tuple[str, ...], rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, columns, delimiter="\t", lineterminator="\n", extrasaction="ignore",
                                quoting=csv.QUOTE_NONE, escapechar="\\")
        writer.writeheader()
        writer.writerows(rows)


def showcase_fields(showcase: Path | None, fields: set[str]) -> dict[str, dict[str, str]]:
    """Each field's Showcase title, value type, unit, encoding and its codes of 0 or more, by code value."""
    if showcase is None:
        return {row["field_id"]: row for row in read(HERE / "showcase-fields.tsv")}
    meta = {row["field_id"]: row for row in read(showcase / "schema1.tsv") if row["field_id"] in fields}
    codes: dict[str, list[tuple[int, str, str]]] = {}
    for row in read(showcase / "schema5.tsv"):
        if float(row["value"]) >= 0:
            codes.setdefault(row["encoding_id"], []).append((float(row["value"]), row["value"], row["meaning"]))
    out = {}
    for fid in sorted(fields, key=int):
        m = meta[fid]
        coding = "; ".join(f"{value}={meaning}" for _, value, meaning in sorted(codes.get(m["encoding_id"], [])))
        out[fid] = {"field_id": fid, "title": m["title"], "value_type": VALUE_TYPES.get(m["value_type"],
                    m["value_type"]), "units": m["units"].strip(), "encoding_id": m["encoding_id"], "coding": coding}
    return out


def source_unit(field: dict[str, str]) -> tuple[str, bool]:
    """The unit the field was measured in, from the Showcase; and whether it was established."""
    kind, units = field["value_type"], field["units"]
    if kind in ("Integer", "Continuous"):
        if units:
            return units.lower().replace("/", " per ").replace("-", " "), True
        if COUNTS.match(field["title"]):
            return "count", True
        return "ordered category code", False
    meanings = [part.split("=", 1) for part in field["coding"].split("; ") if part]
    if field["encoding_id"] in COUNT_ENCODINGS and units:
        counted = sorted((m for _, m in meanings), key=_amount)
        return f"number of {units.lower()}, as category codes ({', '.join(counted)})", True
    if meanings:
        return "ordered category code (" + ", ".join(f"{v} {m}".strip() for v, m in meanings) + ")", True
    return "ordered category code", False


def _amount(meaning: str) -> float:
    """Where a count code sits: "quarter" and "half" below 1, "3+" as 3, "varied" last."""
    named = {"quarter": 0.25, "half": 0.5}
    if meaning in named:
        return named[meaning]
    try:
        return float(meaning.rstrip("+"))
    except ValueError:
        return float("inf")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--showcase", type=Path)
    args = parser.parse_args()
    binary = read(args.evidence / "rescale-ogs-00009-DRAFT.tsv")
    quantitative = {row["analysis_id"]: row for row in read(args.evidence / "ukbb-quantitative.tsv")}
    ordered = read(args.evidence / "ukbb-ordered-list.tsv")
    assert len(binary) == 1846 and all(r["basis"] == "linear_0_1" for r in binary), "1,846 binary traits"
    assert len(ordered) == 397 and all(r["basis"] == "divide_sd" for r in ordered), "397 ordered traits"
    fields = showcase_fields(args.showcase, {q["field"] for q in quantitative.values()})
    write(HERE / "showcase-fields.tsv", ("field_id", "title", "value_type", "units", "encoding_id", "coding"),
          list(fields.values()))
    rows = [{**r, "source_unit": ""} for r in binary]
    for r in sorted(ordered, key=lambda r: int(r["analysis_id"].split("-")[-1])):
        q = quantitative[r["analysis_id"]]
        assert q["category"] == "Categorical Ordered", r["analysis_id"]
        field = fields[q["field"]]
        unit, _ = source_unit(field)
        assert not SAYS_STANDARDISED.search(unit), (r["analysis_id"], unit)
        rows.append({"analysis_id": r["analysis_id"], "basis": "divide_sd", "stored_effect_scale": "sd",
                     "n_cases": "", "n_controls": "",
                     "source": f"{SOURCE}; UK Biobank Showcase field {field['field_id']}",
                     "reason": f"Categorical Ordered in PHESANT, Showcase {field['value_type']}: declared SD units, "
                               "effects on the field's own coding",
                     "source_unit": unit})
    write(HERE / "rescale-ogs-00009.tsv", TABLE_COLUMNS, rows)
    divided = {r["analysis_id"] for r in ordered}
    left = []
    for aid, q in sorted(quantitative.items(), key=lambda item: int(item[0].split("-")[-1])):
        if aid in divided:
            continue
        field = fields[q["field"]]
        reason = CONTINUOUS if q["category"] == "Continuous" else LEFT_ORDERED.get(aid, LEFT_NEAR_ONE)
        left.append({"analysis_id": aid, "analysis_label": q["analysis_label"], "category": q["category"],
                     "showcase_field": field["field_id"], "showcase_value_type": field["value_type"],
                     "implied_sd_from_vcf": f"{float(q['implied_sd']):.4g}", "reason": reason})
    assert len(left) == 271, len(left)
    write(HERE / "unchanged-ogs-00009.tsv", ("analysis_id", "analysis_label", "category", "showcase_field",
                                             "showcase_value_type", "implied_sd_from_vcf", "reason"), left)


if __name__ == "__main__":
    main()
