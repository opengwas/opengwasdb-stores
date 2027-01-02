"""Write OGS-00009's reviewed effect-scale tables from committed evidence alone (#643).

    python3 -m manifest_generation.providers.ukb_b.build_rescale_table [--showcase <dir>] [--out <dir>]

It reads, from `resources/generators/ukb-b/effect-scale-review/`:

- `traits-ogs-00009.tsv`: each of the Store's 2,514 Analyses, with its PHESANT category, UK
  Biobank field, counts, implied SD and what `rescale-effects --plan` made of it (`plan`);
- `showcase-fields.tsv`: each field's UK Biobank Showcase title, value type, unit, encoding
  and codes of 0 or more; with `--showcase`, a directory holding the Showcase's public
  schema 1 and schema 5 as `schema1.tsv` and `schema5.tsv`, it is built from those instead;
- `phesant-data-coding-ordinal-info.csv`: PHESANT's rules for those encodings, its
  `variable-info/data-coding-ordinal-info.txt` at the commit the pipeline ran
  (:data:`PHESANT_COMMIT`): which codes it reassigns, the order it puts them in, and the
  value it gives a questionnaire respondent with no answer.

It checks that the traits are exactly the registered Store's (`stores/OGS-00009/analyses.tsv`),
each once, before it writes anything. The studies an Increment added (`increments/*/analyses.tsv`)
are not among them: they came in on their scales after this correction (#647). It writes `rescale-ogs-00009.tsv`, the table `opengwasdb
rescale-effects` reads; `unchanged-ogs-00009.tsv`, the traits left as they are, with why;
`recoded-ogs-00009.tsv`, the categorical traits whose codes PHESANT changed before the model;
and, with `--showcase`, `showcase-fields.tsv`. Every unit comes from the Showcase and PHESANT,
never from the numbers. See that directory's README.md.
"""

from __future__ import annotations

import argparse
import csv
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from manifest_generation import REPO_ROOT
from ogstores import record_files

#: Where the review's evidence and tables are kept, beside OGS-00009's generator inputs.
HERE = REPO_ROOT / "resources" / "generators" / "ukb-b" / "effect-scale-review"
REGISTERED = REPO_ROOT / "stores" / "OGS-00009" / "analyses.tsv"
#: MRCIEU/PHESANT at the commit whose rules the UK Biobank pipeline's derived variables follow.
PHESANT_COMMIT = "bac7955d63c4a97b6c37cc4e9c0353c9dceeb4b6"
TRAITS = "traits-ogs-00009.tsv"
FIELDS = "showcase-fields.tsv"
PHESANT = "phesant-data-coding-ordinal-info.csv"
TABLE_COLUMNS = ("analysis_id", "basis", "stored_effect_scale", "n_cases", "n_controls", "source", "reason",
                 "source_unit")
FIELD_COLUMNS = ("field_id", "title", "value_type", "units", "encoding_id", "coding")
UNCHANGED_COLUMNS = ("analysis_id", "analysis_label", "category", "showcase_field", "showcase_value_type",
                     "implied_sd_from_vcf", "reason")
RECODED_COLUMNS = ("analysis_id", "analysis_label", "showcase_field", "encoding_id", "showcase_codes",
                   "phesant_rule", "source_unit")
SOURCE = "GWAS-VCF, MRC-IEU UK Biobank pipeline (BOLT-LMM)"
BINARY_REASON = "linear on 0/1: implied SD is sqrt(k(1-k)) within 9%"
EXPECTED = {"linear_0_1": 1846, "divide_sd": 397, "continuous": 256, "near_one": 14, "dispersion": 1}
VALUE_TYPES = {"11": "Integer", "21": "Categorical single", "22": "Categorical multiple", "31": "Continuous"}
#: Showcase encodings whose codes are a number of the field's unit (Oxford WebQ: "1", "2", "3+", "half").
COUNT_ENCODINGS = {"100001", "100002", "100003", "100004", "100005", "100006", "100007", "100016", "100017"}
#: The field PHESANT reads to give a respondent of the 24-hour dietary questionnaire with no answer its
#: default value: such a respondent reported none of the item.
DIETARY_QUESTIONNAIRE = "20082"
#: The titles of Integer fields with no Showcase unit that count something.
COUNTS = re.compile(r"^(number of|lifetime number of|reported occurrences of)", re.IGNORECASE)
#: The engine refuses a unit that says the trait was standardised (`effect_rescale._SAYS_STANDARDISED`).
SAYS_STANDARDISED = re.compile(
    r"\bs\.?d\.?s?\b|standard[\s_-]*deviation|standardi[sz]|z[\s_-]*score|\brank|normali[sz]"
    r"|inverse[\s_-]*normal", re.IGNORECASE)
GENERIC = "ordered category code"
LEFT = {
    "continuous": "Continuous in PHESANT, so inverse-rank normalised before BOLT-LMM: SD units are right (owner, "
                  "27 December 2026: the 256 continuous traits are untouched)",
    "near_one": "implied SD within 5% of 1: divide_sd refuses, as dividing would move the SE by under 5%; its "
                "effect per code is within 5% of per SD, and it is left as published",
    "dispersion": "implied SD 165.7 has dispersion 0.5539 at --plan (opengwasdb 0.47.0), past the build's absolute "
                  "bound of 0.5 though 0.3% of the SD: divide_sd refuses it; left as published, mislabelled, and "
                  "named in the erratum",
}


class TableError(ValueError):
    """The committed evidence does not give the tables; nothing was written."""


def read(path: Path) -> list[dict[str, str]]:
    with record_files.open_text(path) as handle:
        return [{k: (v or "") for k, v in row.items()} for row in csv.DictReader(handle, delimiter="\t",
                                                                                   quoting=csv.QUOTE_NONE)]


def write(path: Path, columns: Sequence[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, columns, delimiter="\t", lineterminator="\n", extrasaction="ignore",
                                quoting=csv.QUOTE_NONE, escapechar="\\")
        writer.writeheader()
        writer.writerows(rows)


def showcase_fields(showcase: Path, fields: set[str]) -> dict[str, dict[str, str]]:
    """Each field's Showcase title, value type, unit, encoding and its codes of 0 or more, by code value."""
    meta = {row["field_id"]: row for row in read(showcase / "schema1.tsv") if row["field_id"] in fields}
    missing = sorted(fields - set(meta), key=int)
    if missing:
        raise TableError(f"the Showcase's schema 1 has no field {', '.join(missing)}")
    codes: dict[str, list[tuple[float, str, str]]] = {}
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


def phesant_rules(path: Path) -> dict[str, dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return {row["dataCode"]: {k: (v or "") for k, v in row.items()} for row in csv.DictReader(handle)}


def _number(text: str) -> float:
    return float(text)


def _code(value: float) -> str:
    return str(int(value)) if value == int(value) else f"{value:g}"


def modelled_codes(meanings: Mapping[str, str], rule: Mapping[str, str]) -> dict[float, list[str]] | None:
    """The values PHESANT gave the field's answers before the model, each with the answers it holds.

    PHESANT's categorical-single path (`WAS/testCatSingle.r` at :data:`PHESANT_COMMIT`):
    `reassignments` first (`a=b`, `NA` dropping the answer); then, where the rule has an
    `ordering`, the listed codes become 1 to N in that order and any other is dropped;
    then `default_value` for a respondent with no answer; then any code below 0 is
    missing. ``None`` where the meaning of a modelled value cannot be established.
    """
    reassign: dict[str, str | None] = {}
    for part in filter(None, rule.get("reassignments", "").split("|")):
        source, _, target = part.partition("=")
        reassign[source] = None if target == "NA" else target
        if target != "NA" and source not in meanings:
            return None  # an answer the Showcase codes below 0, whose meaning is not kept here, is kept
    ordering = [code for code in rule.get("ordering", "").split("|") if code]
    modelled: dict[float, list[str]] = {}
    for code, meaning in meanings.items():
        value = reassign.get(code, code)
        if value is None:
            continue
        if ordering:
            if value not in ordering:
                continue
            number = float(ordering.index(value) + 1)
        else:
            number = _number(value)
            if number < 0:
                continue
        modelled.setdefault(number, []).append(meaning)
    if ordering and len(modelled) != len(ordering):
        return None  # the ordering names a code the Showcase does not give
    default = rule.get("default_value", "")
    if default:
        if rule.get("default_related_field") != DIETARY_QUESTIONNAIRE or _number(default) in modelled:
            return None
        modelled[_number(default)] = ["none"]
    return dict(sorted(modelled.items()))


def source_unit(field: Mapping[str, str], rules: Mapping[str, Mapping[str, str]]) -> tuple[str, bool]:
    """The unit the model saw, from the Showcase and PHESANT; and whether PHESANT recoded the answers first."""
    kind, units = field["value_type"], field["units"]
    if kind in ("Integer", "Continuous"):
        if units:
            return units.lower().replace("/", " per ").replace("-", " "), False
        if COUNTS.match(field["title"]):
            return "count", False
        return GENERIC, False
    meanings = dict(part.split("=", 1) for part in field["coding"].split("; ") if part)
    rule = rules.get(field["encoding_id"])
    if rule is None or not meanings:
        return GENERIC, False
    modelled = modelled_codes(meanings, rule)
    if modelled is None:
        return GENERIC, False
    asis = {_number(code): [meaning] for code, meaning in meanings.items() if _number(code) >= 0}
    recoded = modelled != dict(sorted(asis.items()))
    listed = ", ".join(f"{_code(value)} {' or '.join(held)}".strip() for value, held in modelled.items())
    kind_of = f"{GENERIC}{' as modelled' if recoded else ''} ({listed})"
    if field["encoding_id"] in COUNT_ENCODINGS and units:
        return f"number of {units.lower()}, as {kind_of}", recoded
    return kind_of, recoded


def tables(traits: list[dict[str, str]], fields: Mapping[str, Mapping[str, str]],
           rules: Mapping[str, Mapping[str, str]], registered: Sequence[str]) -> dict[str, list[dict[str, str]]]:
    """The three tables, or :class:`TableError` naming why the evidence does not give them."""
    ids = [t["analysis_id"] for t in traits]
    twice = sorted({a for a in ids if ids.count(a) > 1}) if len(set(ids)) != len(ids) else []
    absent, extra = sorted(set(registered) - set(ids)), sorted(set(ids) - set(registered))
    if twice or absent or extra or len(registered) != len(set(registered)):
        raise TableError(f"the traits are not the registered Store's {len(set(registered))} Analyses, each once: "
                         f"absent {absent[:5]}, not registered {extra[:5]}, listed twice {twice[:5]}")
    plans = {plan: sum(t["plan"] == plan for t in traits) for plan in EXPECTED}
    if plans != EXPECTED or sum(plans.values()) != len(traits):
        raise TableError(f"the traits' plans are {plans}, not the reviewed {EXPECTED}")
    unknown = sorted({t["showcase_field"] for t in traits if t["plan"] != "linear_0_1"} - set(fields), key=int)
    if unknown:
        raise TableError(f"the Showcase fields have no field {', '.join(unknown)}")
    order = sorted(traits, key=lambda t: int(t["analysis_id"].split("-")[-1]))
    rescale = [{"analysis_id": t["analysis_id"], "basis": "linear_0_1", "stored_effect_scale": "log_or",
                "n_cases": t["n_cases"], "n_controls": t["n_controls"], "source": SOURCE, "reason": BINARY_REASON,
                "source_unit": ""} for t in sorted(traits, key=lambda t: t["analysis_id"]) if t["plan"] == "linear_0_1"]
    unchanged, recoded = [], []
    for t in order:
        if t["plan"] == "linear_0_1":
            continue
        field = fields[t["showcase_field"]]
        if t["plan"] != "divide_sd":
            unchanged.append({"analysis_id": t["analysis_id"], "analysis_label": t["analysis_label"],
                              "category": t["category"], "showcase_field": field["field_id"],
                              "showcase_value_type": field["value_type"],
                              "implied_sd_from_vcf": f"{float(t['implied_sd_from_vcf']):.4g}", "reason": LEFT[t["plan"]]})
            continue
        if t["category"] != "Categorical Ordered":
            raise TableError(f"{t['analysis_id']} is divided but is {t['category']} in PHESANT")
        unit, changed = source_unit(field, rules)
        if SAYS_STANDARDISED.search(unit):
            raise TableError(f"{t['analysis_id']}'s unit {unit!r} says it was standardised")
        rescale.append({"analysis_id": t["analysis_id"], "basis": "divide_sd", "stored_effect_scale": "sd",
                        "n_cases": "", "n_controls": "",
                        "source": f"{SOURCE}; UK Biobank Showcase field {field['field_id']}",
                        "reason": f"Categorical Ordered in PHESANT, Showcase {field['value_type']}: declared SD units, "
                                  "effects on the field's coding as modelled",
                        "source_unit": unit})
        if changed:
            rule = rules[field["encoding_id"]]
            recoded.append({"analysis_id": t["analysis_id"], "analysis_label": t["analysis_label"],
                            "showcase_field": field["field_id"], "encoding_id": field["encoding_id"],
                            "showcase_codes": field["coding"],
                            "phesant_rule": "; ".join(f"{k}={rule[k]}" for k in ("reassignments", "ordering",
                                                      "default_value", "default_related_field") if rule.get(k)),
                            "source_unit": unit})
    return {"rescale-ogs-00009.tsv": rescale, "unchanged-ogs-00009.tsv": unchanged,
            "recoded-ogs-00009.tsv": recoded}


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--showcase", type=Path, help="rebuild showcase-fields.tsv from schema1.tsv and schema5.tsv")
    parser.add_argument("--inputs", type=Path, default=HERE, help=argparse.SUPPRESS)
    parser.add_argument("--registered", type=Path, default=REGISTERED, help=argparse.SUPPRESS)
    parser.add_argument("--out", type=Path, default=HERE)
    args = parser.parse_args(argv)
    traits = read(args.inputs / TRAITS)
    needed = {t["showcase_field"] for t in traits if t["showcase_field"]}
    fields = (showcase_fields(args.showcase, needed) if args.showcase
              else {row["field_id"]: row for row in read(args.inputs / FIELDS)})
    added = {row["analysis_id"] for folder in sorted(args.registered.parent.glob("increments/*/"))
             if record_files.stored(folder / "analyses.tsv").is_file() for row in read(folder / "analyses.tsv")} - {t["analysis_id"] for t in traits}
    registered = [row["analysis_id"] for row in read(args.registered) if row["analysis_id"] not in added]
    built = tables(traits, fields, phesant_rules(args.inputs / PHESANT), registered)
    columns = {"rescale-ogs-00009.tsv": TABLE_COLUMNS, "unchanged-ogs-00009.tsv": UNCHANGED_COLUMNS,
               "recoded-ogs-00009.tsv": RECODED_COLUMNS}
    if args.showcase:
        write(args.out / FIELDS, FIELD_COLUMNS, list(fields.values()))
    for name, rows in built.items():
        write(args.out / name, columns[name], rows)


if __name__ == "__main__":
    try:
        main()
    except TableError as exc:
        raise SystemExit(f"ERROR: {exc}; nothing was written") from None
