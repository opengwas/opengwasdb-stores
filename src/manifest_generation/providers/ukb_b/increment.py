"""Render OGS-00009's Increment from its reviewed table (ADR 0046, amendment of 29 December 2026; #647).

OGS-00009 is ukb-b, from one Source Collection. The owner admitted four more data sets to it:
legacy ukb-a and ukb-d, Mbatchou 2021 and Zoodsma 2025. The shared pipeline adds rows to a Store it
made from a release config; this one takes a reviewed table instead, one row a study, because what
each study needed (its counts, its scale, its floor, which file) was decided study by study:

    python3 -m manifest_generation.providers.ukb_b.increment \\
        --table resources/generators/ukb-b/splice-0001/analyses.tsv --work-dir DIR --out DIR/rendered \\
        --resolver ENGINE/bin/opengwasdb --reason TEXT [--only ID ...]
    python3 -m manifest_generation.emit OGS-00009 --increment --from DIR/rendered \\
        --selection DIR/roster.tsv --command "..."

Before a row is written:

- its prepared file is walked back, record by record (``file_lineage``), to the source file and
  checksum the table names, and every file on the way is hashed;
- a file whose effects were rescaled was rescaled with the case fraction of the row's own counts;
- the resolver reads it on GRCh38 (``opengwasdb resolve-analyses``), and a file whose frequencies
  run against its alleles, whose effects disagree with its p-values, or whose ancestry is not
  European stops the render. A study is never left out silently;
- a study whose file reports no frequencies borrows another's, which cannot test its own direction
  or ancestry (ADR 0046 §8). ``direction-checks.tsv`` beside the table must hold a comparison of
  the file it is read from, and its ancestry is its publication's;
- its licence is the one its collection's licence table gives it.

Every row is on GRCh38, because the build drops a variant declared under two assemblies.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from ogstores import bundle as bundle_module
from ogstores import increment as increment_module
from ogstores import licences, record_files

from manifest_generation import REPO_ROOT, file_lineage
from manifest_generation import resolution_agreement as agreement
from manifest_generation.acquisition_manifest import lifted_lineage
from manifest_generation.emit import IncrementCandidate
from manifest_generation.file_lineage import ChainError, HashCache
from manifest_generation.generate_candidate import write_rendered_increment
from manifest_generation.p_value_tests import DirectionCheck, read_direction_checks
from manifest_generation.resolution_area import ResolutionArea
from manifest_generation.source_inventory import sha256_file

STORE_ID = "OGS-00009"
ANCESTRY = Path("/data/opengwasdb/reference/ancestry-mixture")
#: The settings OGS-00011's Increments resolve under, less its variant reference: OGS-00009 has its own axis.
SETTINGS: tuple[str, ...] = (
    "--ancestry-reference", str(ANCESTRY / "ref_freqs.hg38.tsv.gz"),
    "--ancestry-groups", str(ANCESTRY / "ancestry_groups.tsv"),
    "--reference-build", "GRCh38", "--default-source-reader-capability", "opengwasdb.gwas-ssf",
    "--maf-floor", "0.01", "--tau", "0.5", "--delta", "0.2", "--n-min", "5000", "--residual-max", "0.06",
)
#: Each Source Collection's redistribution terms, as the owner ruled them (#647).
TERMS: Mapping[str, Mapping[str, str]] = {
    "opengwas-gwas-vcf": {
        "terms": "Legacy OpenGWAS copies of the Neale Lab's public UK Biobank results. The owner ruled "
                 "redistribution permitted on 27 December 2026.",
        "url": "https://github.com/opengwas/opengwasdb-stores/issues/647#issuecomment-8130376157",
        "read_on": "2026-12-27", "status": "permitted",
    },
    "gwas-catalog-ssf": {
        "terms": "NHGRI-EBI GWAS Catalog summary statistics: CC0 1.0 (Zoodsma 2025), or, submitted before March "
                 "2021, the EMBL-EBI Terms of Use (Mbatchou 2021). The owner ruled these terms permitted on "
                 "27 December 2026.",
        "url": "https://github.com/opengwas/opengwasdb-stores/issues/647#issuecomment-8131260403",
        "read_on": "2026-12-27", "status": "permitted",
    },
}
#: Files hashed between saves of the hash cache.
HASH_BATCH = 256
#: The columns the Store's table gains, in order after the ones it has.
ADDED_COLUMNS: tuple[str, ...] = (
    "source_reader_capability", "source_assembly", "source_url", "downloaded_file", "info_score_threshold",
    "imputation_score_column", "imputation_score_kind", "imputation_score_provenance", "maf_threshold",
    "p_value_test", "eaf_source",
)
#: Copied from the reviewed table as they are.
REVIEWED: tuple[str, ...] = (
    "analysis_label", "trait_ontology_label", "trait_ontology_id", "license", "publication_pmid", "consortium",
    "first_author", "source_url", "original_effect_scale", "original_sd", "original_sd_method",
    "stored_effect_scale", "sample_size", "n_cases", "n_controls", "analysis_group_id", "eaf_source",
)


class SpliceError(ValueError):
    """The Increment cannot be rendered from the reviewed table; nothing was written."""


def _refuse(problems: Sequence[str], what: str) -> None:
    if problems:
        shown = "\n  - ".join(problems[:20])
        more = f"\n  ... and {len(problems) - 20} more" if len(problems) > 20 else ""
        raise SpliceError(f"{len(problems)} {what}:\n  - {shown}{more}")


def read_table(path: Path, only: Sequence[str] = ()) -> list[dict[str, str]]:
    with Path(path).open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    ids = [row["analysis_id"] for row in rows]
    if len(set(ids)) != len(ids):
        raise SpliceError(f"{path} names an Analysis twice")
    if missing := sorted(set(only) - set(ids)):
        raise SpliceError(f"{path} has no {', '.join(missing)}")
    if unknown := {row["source_collection_id"] for row in rows} - set(TERMS):
        raise SpliceError(f"{path} names Source Collections with no terms: {sorted(unknown)}")
    return [row for row in rows if not only or row["analysis_id"] in set(only)]


def _origin(path: Path, sha256: str) -> list[dict[str, Any]]:
    """The lift that made a file with no shared record beside it, or ``[]`` for a source's own file."""
    where = path.parent / f"{file_lineage.stem(path)}.conversion.json"
    if not where.is_file():
        return []
    record = file_lineage.read_record(where)
    file_lineage.require_output(record, where, path, sha256)
    return [file_lineage.step("lift", where, [(record["source_file"], record["source_sha256"])], (str(path), sha256))]


def lineage(row: Mapping[str, str]) -> list[dict[str, Any]]:
    """The recorded steps from the reviewed source file to the prepared one; at least one."""
    path = Path(row["prepared_file"])
    claimed = ""
    for suffix in ("repair.json", "frequency.json", "conversion.json"):
        where = path.parent / f"{file_lineage.stem(path)}.{suffix}"
        if where.is_file():
            claimed = str(file_lineage.read_record(where).get("output_sha256", ""))
            break
    else:
        raise ChainError("missing_file", f"{path} has no record beside it")
    steps = file_lineage.derivation(path, claimed, earlier=_origin)
    first = steps[0]["inputs"][0]
    if (first["location"], first["sha256"]) != (row["source_file"], row["source_sha256"]):
        raise ChainError("checksum_mismatch", f"{path} was made from {first['location']} ({first['sha256']}), not the "
                         f"reviewed {row['source_file']} ({row['source_sha256']})")
    return steps


def sidecar_rows(row: Mapping[str, str], steps: Sequence[Mapping[str, Any]]) -> tuple[str | None, str | None]:
    """The row's ``source_repairs.tsv`` and ``source_lifts.tsv`` lines, each None where it was not repaired or lifted."""
    analysis_id, final = row["analysis_id"], str(steps[-1]["output"]["sha256"])
    repair = lift = None
    for step in steps:
        if step["step"] == "lift":
            cells = lifted_lineage(Path(step["record"]), acquired_sha256=step["output"]["sha256"])
            lift = bundle_module.lift_row(analysis_id, row["source_sha256"], final, json.loads(cells["lift"]))
        elif step["step"] == "repair":
            cells = file_lineage.changed_file_cells([step]) or {}
            repair = "\t".join({
                "analysis_id": analysis_id, "repair": cells["repair"], "fault": cells["fault"],
                "original_sha256": row["source_sha256"], "sha256": final, "parameters": cells["repair_parameters"],
            }[column] for column in bundle_module.SOURCE_REPAIRS_COLUMNS)
            used = json.loads(cells["repair_parameters"] or "{}").get("case_fraction")
            cases, controls = int(row["n_cases"]), int(row["n_controls"])
            if used is None or abs(used - cases / (cases + controls)) > bundle_module.REPAIR_PARAMETER_TOLERANCE:
                raise ChainError("error", f"{analysis_id} was rescaled with case fraction {used}, not its own "
                                 f"{cases} cases and {controls} controls")
    if (repair is not None) != (row["source_collection_id"] == "opengwas-gwas-vcf"
                                and row["stored_effect_scale"] == "log_or"):
        raise ChainError("error", f"{analysis_id} stores {row['stored_effect_scale']} and its file was "
                         f"{'' if repair else 'not '}rescaled")
    return repair, lift


def analyses_row(row: Mapping[str, str], sha256: str, size: int, method: str) -> dict[str, str]:
    """One ``analyses.tsv`` row, but for its index."""
    analysis_id, prepared = row["analysis_id"], Path(row["prepared_file"])
    cases = bool(row["n_cases"])
    return {
        **{column: row[column] for column in REVIEWED},
        "analysis_id": analysis_id, "source_analysis_id": analysis_id, "source_label": row["analysis_label"],
        "trait_ontology_mapping_method": "source_provided" if row["trait_ontology_id"] else "unmapped",
        "source_file": str(prepared), "downloaded_file": prepared.name, "checksum": sha256,
        "checksum_algorithm": "sha256", "size_bytes": str(size), "source_genome_build": "GRCh38",
        "source_assembly": "hg38", "source_reader_capability": "opengwasdb.gwas-ssf",
        "source_ancestry_label": "European", "assigned_ancestry": "EUR", "ancestry_assignment_method": method,
        "sample_size_kind": "case_control" if cases else "total", "sample_size_scope": "analysis_level",
        "maf_threshold": row["maf_threshold"] or "NaN", "info_score_threshold": "NaN", "p_value_test": "wald_1df",
        "inclusion_reason": "reviewed_splice_table",
    }


def licence_problem(row: Mapping[str, str]) -> str | None:
    """Why a row's licence is not the one its collection's licence table gives it, or None."""
    table = licences.directory(REPO_ROOT) / f"{row['source_collection_id']}.tsv"
    if not table.is_file():
        return None  # the legacy UK Biobank copies share the published Analyses' one licence
    found = licences.licence_for(table, row["analysis_id"])
    if found is None or found.licence != row["license"]:
        return f"{row['analysis_id']}: its licence is {row['license']!r}, and {table.name} gives " \
               f"{found.licence if found else 'none'}"
    return None


def scale_problem(row: Mapping[str, str], sha256: str, checks: Mapping[str, Mapping[str, str]]) -> str | None:
    """Why a study declared per SD cannot go in: no reviewed measurement of the file it reads (ADR 0046 §9), or None."""
    if row["original_sd_method"] != "declared_standardised":
        return None
    check = checks.get(row["analysis_id"])
    if check is None or check["source_sha256"] != sha256:
        return f"{row['analysis_id']}: it is declared per SD, and no scale check names the file it reads"
    if not (0.9 < float(check["implied_sd"]) < 1.1 or (check["outcome"] == "accepted" and check["reason"])):
        return f"{row['analysis_id']}: its file implies an SD of {check['implied_sd']}, which no reviewer accepted"
    return None


def judge(row: Mapping[str, str], record: Mapping[str, Any], sha256: str,
          check: DirectionCheck | None) -> tuple[str, str | None]:
    """How a study's ancestry was assigned, and why the study cannot go in, or None."""
    analysis_id = row["analysis_id"]
    if record.get("error"):
        return "", f"{analysis_id}: the resolver failed: {record['error']}"
    ancestry = record["ancestry"]
    effects = record["diagnostics"].get("effect_consistency") or {}
    if effects.get("refused"):
        return "", f"{analysis_id}: its effects disagree with its p-values ({effects.get('refused_by')})"
    if row["eaf_source"] == "reference_panel":
        if check is None or check.source_sha256 != sha256:
            return "", f"{analysis_id}: its frequencies are borrowed, and no direction check names the file it reads"
        if check.outcome == "failed":
            return "", f"{analysis_id}: its effects run against {check.compared_with}'s ({check.reason})"
        return "source_trusted_no_af", None
    if ancestry["eaf_orientation"] != "passed":
        return "", (f"{analysis_id}: its frequencies are not those of its effect alleles "
                    f"({ancestry['eaf_orientation']}, r = {ancestry['eaf_orientation_r']})")
    if ancestry["assigned_ancestry"] == "EUR":
        return "af_assigned", None
    if ancestry["dominant_superpop"] == "EUR":
        return "source_fallback", None
    return "", f"{analysis_id}: its frequencies are {ancestry['dominant_superpop']}, not EUR"


def _tsv(columns: Sequence[str], rows: Sequence[Mapping[str, str]]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, columns, delimiter="\t", lineterminator="\n", restval="")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


def resolve(collection: str, rows: Sequence[Mapping[str, str]], *, resolver: Path, work_dir: Path, workers: int,
            area_root: Path) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Resolve one Source Collection's rows, and what the declaration records of it."""
    folder = work_dir / collection
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / "analyses.tsv"
    manifest.write_text(_tsv(list(rows[0]), rows), encoding="utf-8")
    argv = [str(resolver), agreement.RESOLVER_SUBCOMMAND, str(manifest), str(folder / "records"), *SETTINGS,
            "--n-workers", str(min(workers, len(rows))), "--resume"]
    with (folder / "resolver.log").open("w", encoding="utf-8") as log:
        code = subprocess.run(argv, stdout=log, stderr=subprocess.STDOUT, check=False).returncode
    if code:
        raise SpliceError(f"{collection}: the resolver exited {code}; see {folder / 'resolver.log'}")
    records = {row["analysis_id"]: json.loads((folder / "records" / f"{row['analysis_id']}.json").read_text())
               for row in rows}
    index = json.loads((folder / "records" / "index.json").read_text())
    files = {value: sha256_file(Path(value)) for flag, value in zip(SETTINGS, SETTINGS[1:])
             if flag in ("--ancestry-reference", "--ancestry-groups")}
    digest = agreement.settings_digest(SETTINGS, files)
    resolver_block = {"argv": argv, "settings_digest": digest, "settings_formula": agreement.SETTINGS_FORMULA}
    evidence = ResolutionArea(area_root / collection)

    def keep(name: str, document: Any) -> tuple[str, str]:
        path = folder / name
        path.write_text(json.dumps(document, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        return str(evidence.keep_evidence(path)), sha256_file(path)

    receipt, receipt_sha = keep("receipt.json", {
        "store_id": STORE_ID, "source_collection_id": collection, "resolver": resolver_block, "file_sha256": files,
        "manifest_sha256": sha256_file(manifest), "records": records,
    })
    return records, {"resolver": resolver_block, "resolver_receipt": receipt, "resolver_receipt_sha256": receipt_sha,
                     "keep": keep, "engine": {key: index[key] for key in ("opengwasdb_version", "opengwasdb_git_hash")}}


def render(table: Path, *, out: Path, work_dir: Path, resolver: Path, reason: str, commands: Sequence[str],
           only: Sequence[str] = (), workers: int = 32, hash_cache: Path | None = None,
           registry_root: Path = REPO_ROOT / "stores", area_root: Path) -> IncrementCandidate:
    """Check every row, resolve it and write the rendered Increment and its roster; see the module docstring."""
    rows = read_table(table, only)
    with record_files.open_text(registry_root / STORE_ID / "analyses.tsv") as handle:
        header = handle.readline().rstrip("\n").split("\t")
    columns = [*header, *(column for column in ADDED_COLUMNS if column not in header)]

    _refuse([why for row in rows if (why := licence_problem(row))], "studies with another licence than their table's")
    direction_table = table.parent / "direction-checks.tsv"
    directions = read_direction_checks(direction_table if direction_table.is_file() else None)
    scale_table = table.parent / "scale-checks.tsv"
    scales = {check["analysis_id"]: check for check in csv.DictReader(
        scale_table.read_text(encoding="utf-8").splitlines(), delimiter="\t")} if scale_table.is_file() else {}
    walked, sidecars, problems = {}, {}, []
    for row in rows:
        try:
            walked[row["analysis_id"]] = lineage(row)
            sidecars[row["analysis_id"]] = sidecar_rows(row, walked[row["analysis_id"]])
        except (ChainError, ValueError, KeyError) as exc:
            problems.append(f"{row['analysis_id']}: {exc}")
    _refuse(problems, "studies whose file cannot be followed to its reviewed source")
    claims = {a: file_lineage.claims(steps) for a, steps in walked.items()}
    work_dir.mkdir(parents=True, exist_ok=True)
    cache, hashes = HashCache(hash_cache or work_dir / "hashes.tsv"), {}
    locations = list(dict.fromkeys(location for claimed in claims.values() for location in claimed))
    for start in range(0, len(locations), HASH_BATCH):  # about 1 TB in all, so a run cut short keeps what it hashed
        hashes |= cache.hash_all(locations[start:start + HASH_BATCH], workers)
        cache.save()
    for analysis_id, claimed in claims.items():
        try:
            file_lineage.check_claims(claimed, hashes)
        except ChainError as exc:
            problems.append(f"{analysis_id}: {exc}")
    _refuse(problems, "studies whose files are not the bytes their records claim")
    _refuse([why for row in rows if (why := scale_problem(row, walked[row["analysis_id"]][-1]["output"]["sha256"], scales))],
            "studies whose scale was not checked")

    built, sources = {}, []
    for collection in dict.fromkeys(row["source_collection_id"] for row in rows):
        own = [row for row in rows if row["source_collection_id"] == collection]
        manifest = [{"analysis_index": str(i), **analyses_row(
            row, walked[row["analysis_id"]][-1]["output"]["sha256"], Path(row["prepared_file"]).stat().st_size,
            "source_fallback")} for i, row in enumerate(own)]
        records, entry = resolve(collection, manifest, resolver=resolver, work_dir=work_dir, workers=workers,
                                 area_root=area_root)
        verdicts = {cells["analysis_id"]: judge(cells, records[cells["analysis_id"]], cells["checksum"],
                                                directions.get(cells["analysis_id"])) for cells in manifest}
        problems += [why for _method, why in verdicts.values() if why]
        for cells in manifest:
            built[cells["analysis_id"]] = {**cells, "ancestry_assignment_method": verdicts[cells["analysis_id"]][0]}
        keep, engine = entry.pop("keep"), entry.pop("engine")
        report, _sha = keep("preflight.json", {"derivations": {row["analysis_id"]: walked[row["analysis_id"]] for row in own}})
        reviewed = _tsv(list(own[0]), own)
        inventory = work_dir / collection / "reviewed.tsv"
        inventory.write_text(reviewed, encoding="utf-8")
        digest = sha256_file(inventory)
        policy, policy_sha = keep("policy.json", {"settings": list(SETTINGS), "gates": judge.__doc__, "direction_checks_sha256": sha256_file(direction_table) if directions else None,
                                                  "scale_checks_sha256": sha256_file(scale_table) if scales else None,
                                                  "reviewed_table_sha256": sha256_file(table)})
        sources.append({
            "source_collection_id": collection, "inventory_snapshot_id": f"{STORE_ID.lower()}-splice-{digest[:12]}",
            "inventory_tsv_sha256": digest, "preflight_report": report, **entry,
            "collection_policy_digest": policy_sha, "redistribution": dict(TERMS[collection]), "rows": len(own),
        })
    _refuse(problems, "studies the resolver does not admit")

    ordered = [{**built[row["analysis_id"]], "analysis_index": str(i)} for i, row in enumerate(rows)]
    files = {increment_module.SOURCE_COLLECTIONS_SIDECAR: _tsv(increment_module.SOURCE_COLLECTIONS_COLUMNS, [
        dict(zip(increment_module.SOURCE_COLLECTIONS_COLUMNS, (row["analysis_id"], row["source_collection_id"])))
        for row in rows])}
    for at, name in enumerate((increment_module.SOURCE_REPAIRS_NAME, increment_module.SOURCE_LIFTS_NAME)):
        if lines := [cells[at] for cells in sidecars.values() if cells[at]]:
            files[name] = "\n".join(["\t".join(increment_module.CREATED_BY_FOLD[name]), *lines]) + "\n"
    candidate = IncrementCandidate(
        store_id=STORE_ID, reason=reason, commands=tuple(commands), analyses_tsv=_tsv(columns, ordered), sidecars=files,
        generator_version="sha256:" + sha256_file(Path(__file__)), source_snapshot={"sources": sources},
        resolver=engine,
        created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    (work_dir / "roster.tsv").write_text("analysis_id\n" + "".join(f"{row['analysis_id']}\n" for row in rows))
    write_rendered_increment(candidate, out)
    return candidate


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render OGS-00009's Increment from its reviewed table.")
    parser.add_argument("--table", required=True, type=Path)
    parser.add_argument("--work-dir", required=True, type=Path, help="holds the resolver's records, logs and the roster")
    parser.add_argument("--out", required=True, type=Path, help="the rendered Increment, for emit --from")
    parser.add_argument("--resolver", required=True, type=Path, help="the opengwasdb executable that resolves")
    parser.add_argument("--reason", required=True)
    parser.add_argument("--only", nargs="+", default=[], metavar="ID", help="these studies only, for a trial")
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--hash-cache", type=Path, help="default: hashes.tsv in --work-dir")
    parser.add_argument("--registry-root", type=Path, default=REPO_ROOT / "stores")
    parser.add_argument("--resolution-root", type=Path, default=Path("/data/opengwasdb/work/resolution"))
    args = parser.parse_args(argv)
    given = list(sys.argv[1:] if argv is None else argv)
    try:
        candidate = render(
            args.table, out=args.out, work_dir=args.work_dir, resolver=args.resolver, reason=args.reason,
            commands=(" ".join(["python3 -m manifest_generation.providers.ukb_b.increment", *given]),), only=args.only,
            workers=args.workers, hash_cache=args.hash_cache, registry_root=args.registry_root,
            area_root=args.resolution_root)
    except (SpliceError, ChainError, OSError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(f"Rendered {len(candidate.analyses_tsv.splitlines()) - 1} rows into {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
