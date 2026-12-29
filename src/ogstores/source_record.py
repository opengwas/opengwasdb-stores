"""Write an increment's `source-record.json`: the owner-attested facts SOURCE did not record (ADR 0045 §6).

A Store built before the engine recorded its rsID policy, its rows' effective
assembly, and the digests of its Variant Reference, reference panel and LD
panel cannot pin an Increment to itself. `splice-release --source-record`
takes those facts instead (opengwasdb ADR 0109 §3, §9), and the registry
writes them here, from the published release's own records, into the open
Increment Bundle, where the owner's acceptance digest binds them.

    python3 -m ogstores.source_record OGS-00011 --increment 1 \\
        --attested-by "<owner>" --variant-reference-sha256 <hex> --ld-panel-digest <digest> \\
        [--reference-panel-sha256 <hex>] [--registry-root stores] [--artifact-root <root>]

What it reads, and what it refuses:

- `rsid_conflict_policy` is `records/build.json`'s `--on-rsid-conflict`, which
  must equal the Validation Record's `observed.rsid_conflicts.policy`;
- `source_assembly` is the effective assembly of every admitted row of the
  published `work/analyses.tsv`: the row's `source_assembly` where the column
  is present, otherwise the build's `--source-assembly`. One assembly for
  every row is required, and it must agree with each row's
  `source_genome_build`, which must be present and not blank. A default flag
  alone is never a per-row record;
- `reference_panel_sha256` is an explicit null when the build took no
  `--reference-panel`; a build that took one needs the owner's attested digest;
- `indexed_subsets` are, for each subset `build.yaml` declares, its
  `completion-indexed-subset-<name>.json`'s (or, for a Store that is not
  completed, `indexed-subset-<name>.json`'s) `--variant-list` and
  `--overflow-only`; a declared subset without its record refuses;
- `variant_reference_sha256` and `ld_panel_digest` are the owner's attested
  values, given on the command line. A path, an mtime or a digest taken now
  does not show what the build read, so this never computes them; it records
  the recorded paths beside them in `evidence`;
- `attested_by` is required.

A 0.4.0 source uses its CPRA and dbSNP declarations instead of the legacy
rsID policy. Pass --reference-evidence LOCATOR and a --dbsnp-input-sha256
dbsnp/FILE=SHA256 for each consumed file as part of the owner's attestation.
The LD panel digest comes from completed source provenance. The writer checks
the source through the engine's info command (ADR 0023).

For a Dense Store (opengwasdb ADR 0125) the attestation is what its release never recorded, the
dbSNP files its build read, beside what identifies that release. It takes no
--variant-reference-sha256, --reference-panel-sha256 or source assembly: an
Increment for it is placed on the Store's own Variant Axis, whatever its sources' assembly.

A Store corrected in place (ADR 0045, amendment of 17 Dec 2026) keeps no
`records/complete.json` and no `completion-indexed-subset-<name>.json`: a
correction's completion phase is its `correction` step. Its completion register
record names the accepted correction and the archive of the release it replaced
(`replaced_archive`), and so on back through every earlier correction. The
writer looks for each step record there, newest first. Where none of them keeps
one, which is OGS-00011's case (#619, #647), it derives what it needs:

- the LD panel's path, ancestry and digest from the published Store's own
  Completion provenance (`opengwasdb info`), bound to the correction by the
  candidate fingerprint the correction recorded, through each ADR 0044 post addition
  since (each archived Store, walked back to the candidate, kept the release and its
  Completion provenance, and each addition ran ADR 0044's sequence: the Top Hits recount
  first, the added steps, the regenerated overview last). The Build's `--byte-genome`
  and `--dbsnp` are checked against the nearest `completion-validate.json`
  instead of a Completion argv;
- each Indexed Variant Subset from `build.yaml`'s declaration, which the
  correction's post step `completion-indexed-subset-<name>` ran from, checked
  against the published subset's recorded `input_sha256`. Its `--overflow-only`
  value is the one fact no record or Store keeps: it is `build.yaml`'s, and
  `evidence` says so.

The writer only updates a candidate increment before the owner accepts it.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ogstores import bundle as bundle_module
from ogstores import increment, paths, register, run
from ogstores.store_info import run_engine_json

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
#: `source_genome_build` spellings, and the assembly each names.
GENOME_BUILD_ASSEMBLIES: dict[str, str] = {
    "grch38": "hg38", "hg38": "hg38", "grch37": "hg19", "hg19": "hg19",
}
COMPLETION_SUBSET_PREFIX: str = "completion-indexed-subset-"
BUILD_SUBSET_PREFIX: str = "indexed-subset-"


class SourceRecordError(RuntimeError):
    """The attestation cannot be written; nothing was."""


def _flag(argv: Sequence[str], flag: str) -> str | None:
    """The value of `flag` in an argv, in either spelling; None when absent."""
    for index, token in enumerate(argv):
        if token == flag and index + 1 < len(argv):
            return str(argv[index + 1])
        if token.startswith(f"{flag}="):
            return token.split("=", 1)[1]
    return None


def _record(store_id: str, step: str, root: Path) -> dict[str, Any]:
    path = paths.record_path(store_id, step, root=root)
    try:
        record = run.read_record(path)
    except ValueError as exc:
        raise SourceRecordError(str(exc)) from exc
    if record is None or not isinstance(record.get("argv"), list):
        raise SourceRecordError(f"{store_id}: no step record with an argv at {path}")
    if not all(isinstance(arg, str) for arg in record["argv"]):
        raise SourceRecordError(f"{store_id}: the Step Record argv must contain strings at {path}")
    return record


CORRECTION_STEP: str = "correction"
COMPLETION_REGISTER_STEP: str = "completion-register"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        record = run.read_record(path)
    except ValueError as exc:
        raise SourceRecordError(str(exc)) from exc
    return record if isinstance(record, dict) else None


def correction_records(store_id: str, root: Path) -> tuple[Mapping[str, Any] | None, list[Path]]:
    """The correction that published the Store, and the records directories to search, newest first.

    ``(None, [records/])`` for a Store a correction did not publish. Otherwise the correction block
    its completion register record names, and that Store's ``records/`` followed by each archived
    release's, by each completion register record's ``replaced_archive``.
    """
    records = paths.records_dir(store_id, root=root)
    register_record = _read_json(records / f"{COMPLETION_REGISTER_STEP}.json")
    correction = register_record.get("correction") if register_record else None
    inputs = {Path(str(i)).stem for i in (register_record or {}).get("inputs") or []}
    if not (register_record and register_record.get("success") is True and isinstance(correction, Mapping)
            and correction.get("producer") == CORRECTION_STEP and CORRECTION_STEP in inputs
            and (records / f"{CORRECTION_STEP}.json").is_file()):
        return None, [records]
    searched = [records]
    while register_record and register_record.get("replaced_archive"):
        archived = Path(str(register_record["replaced_archive"])) / "records"
        if archived in searched:
            break
        searched.append(archived)
        register_record = _read_json(archived / f"{COMPLETION_REGISTER_STEP}.json")
    return correction, searched


def _nearest_record(store_id: str, step: str, searched: Sequence[Path]) -> tuple[dict[str, Any], Path] | None:
    """The newest `<step>.json` with an argv among `searched`, and where it is."""
    for directory in searched:
        path = directory / f"{step}.json"
        record = _read_json(path) if path.is_file() else None
        if record is not None:
            if not isinstance(record.get("argv"), list) or not all(isinstance(a, str) for a in record["argv"]):
                raise SourceRecordError(f"{store_id}: the Step Record argv must contain strings at {path}")
            return record, path
    return None


def _where(path: Path, root: Path, store_id: str) -> str:
    """`records/<name>` for the Store's own record, else its full path."""
    return f"records/{path.name}" if path.parent == paths.records_dir(store_id, root=root) else str(path)


def published_subset_input_sha256(store_path: Path, name: str, *, layout: str | None = "hybrid") -> str:
    """The sha256 of the variant list the published Store's Indexed Variant Subset `name` was built from.

    Read from the subset group's own recorded attributes
    (`dense/data.zarr/indexed_subsets/<name>/zarr.json`, `input_sha256`; a
    Dense Store's own `data.zarr`), the value the engine's `overview.html`
    shows, so no engine module is imported.
    """
    grid = Path(store_path) if layout == "dense" else Path(store_path) / "dense"
    group = grid / "data.zarr" / "indexed_subsets" / name / "zarr.json"
    try:
        value = dict(json.loads(group.read_text(encoding="utf-8"))["attributes"]).get("input_sha256")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SourceRecordError(
            f"the published Store has no readable Indexed Variant Subset {name!r} ({group}): {exc!r}") from exc
    if not isinstance(value, str) or not value:
        raise SourceRecordError(f"the published Indexed Variant Subset {name!r} records no input_sha256 in {group}")
    return value


def _effective_assembly(store_id: str, root: Path, default: str | None, *, canonical: bool = False) -> str:
    path = paths.build_manifest_path(store_id, root=root)
    if not path.is_file():
        raise SourceRecordError(f"{store_id}: no published build manifest at {path}")
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE))
    assemblies: dict[str, list[str]] = {}
    for row in rows:
        effective = (row.get("source_assembly") or "").strip() or default
        if not effective:
            raise SourceRecordError(
                f"{store_id}: row {row.get('analysis_id')!r} has no source_assembly and the build gave no "
                "--source-assembly, so its effective assembly is unknown"
            )
        declared = (row.get("source_genome_build") or "").strip()
        if not declared:
            raise SourceRecordError(
                f"{store_id}: row {row.get('analysis_id')!r} has a blank source_genome_build, so its effective "
                f"assembly {effective!r} cannot be confirmed"
            )
        named = GENOME_BUILD_ASSEMBLIES.get(declared.lower())
        effective_build = GENOME_BUILD_ASSEMBLIES.get(effective.lower()) if canonical else effective.lower()
        if named is None or named != effective_build:
            raise SourceRecordError(
                f"{store_id}: row {row.get('analysis_id')!r} has effective assembly {effective!r} but "
                f"source_genome_build {declared!r}"
            )
        assembly = {"hg38": "GRCh38", "hg19": "GRCh37"}[named] if canonical else effective
        assemblies.setdefault(assembly, []).append(str(row.get("analysis_id")))
    if len(assemblies) != 1:
        shown = {k: v[:3] for k, v in assemblies.items()}
        raise SourceRecordError(f"{store_id}: the published rows' effective assemblies differ: {shown}")
    return next(iter(assemblies))


#: The overflow-only policy a Dense Store's subset is rebuilt under: it has no Overflow, so no build
#: of it took one, and `refuse` is the engine's own default.
DENSE_SUBSET_POLICY: str = "refuse"


def _indexed_subsets(b: bundle_module.Bundle, root: Path) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    prefix = COMPLETION_SUBSET_PREFIX if b.completes_own_store else BUILD_SUBSET_PREFIX
    declared = [d for d in b.build.get(bundle_module.INDEXED_SUBSETS_KEY) or [] if isinstance(d, dict)]
    correction, searched = correction_records(b.store_id, root)
    subsets: dict[str, dict[str, str]] = {}
    evidence: dict[str, str] = {}
    for entry in declared:
        name = entry.get("name")
        step = f"{prefix}{name}"
        found = _nearest_record(b.store_id, step, searched)
        if found is None and correction is not None:
            subsets[name], evidence[name] = _corrected_subset(b, root, entry, step, searched)
            continue
        if found is None:
            raise SourceRecordError(
                f"{b.store_id}: no step record with an argv at {paths.record_path(b.store_id, step, root=root)}")
        record, path = found
        variant_list = _flag(record["argv"], "--variant-list")
        policy = DENSE_SUBSET_POLICY if b.layout == "dense" else _flag(record["argv"], "--overflow-only")
        if not variant_list or not policy:
            raise SourceRecordError(f"{b.store_id}: {path.name} names no --variant-list or --overflow-only")
        subsets[name] = {"variant_list_path": variant_list, "overflow_only": policy}
        evidence[name] = f"{_where(path, root, b.store_id)} argv --variant-list" + (
            "; a Dense Store has no Overflow" if b.layout == "dense" else ", --overflow-only")
    return subsets, evidence


def _corrected_subset(
    b: bundle_module.Bundle, root: Path, entry: Mapping[str, Any], step: str, searched: Sequence[Path],
) -> tuple[dict[str, str], str]:
    """A subset of a corrected Store whose step record nothing kept: build.yaml's, checked against the Store."""
    name = entry.get("name")
    correction_record = _read_json(paths.record_path(b.store_id, CORRECTION_STEP, root=root)) or {}
    if step not in (correction_record.get("post_steps") or []):
        raise SourceRecordError(
            f"{b.store_id}: no {step}.json in {', '.join(map(str, searched))}, and records/correction.json's "
            f"post_steps do not name {step}, so nothing shows the subset was rebuilt from build.yaml")
    options = entry.get("options") if isinstance(entry.get("options"), Mapping) else {}
    variant_list, checksum = entry.get("variant_list"), entry.get("checksum")
    policy = DENSE_SUBSET_POLICY if b.layout == "dense" else options.get("overflow-only")
    if not variant_list or not policy or not checksum:
        raise SourceRecordError(f"{b.store_id}: build.yaml's indexed subset {name!r} gives no variant_list, "
                                "options.overflow-only or checksum")
    built_from = published_subset_input_sha256(
        paths.store_path(b.store_id, root=root), str(name), layout=b.layout)
    if built_from != checksum:
        raise SourceRecordError(
            f"{b.store_id}: the published Indexed Variant Subset {name!r} was built from a variant list of sha256 "
            f"{built_from}, not build.yaml's {checksum}")
    return {"variant_list_path": str(variant_list), "overflow_only": str(policy)}, (
        f"build.yaml indexed_subsets {name} variant_list and options.overflow-only, the declaration "
        f"records/correction.json's post step {step} ran from; the published subset's input_sha256 is "
        f"build.yaml's checksum {checksum}. No {step}.json is kept in {', '.join(map(str, searched))}" + (
            "; a Dense Store has no Overflow" if b.layout == "dense"
            else ", so the overflow-only value is recorded nowhere but build.yaml")
    )


def build_source_record(
    store_id: str,
    number: int,
    *,
    registry_root: Path | str,
    artifact_root: Path | str,
    attested_by: str | None,
    variant_reference_sha256: str | None,
    ld_panel_digest: str | None,
    reference_panel_sha256: str | None = None,
    dbsnp_input_sha256: Sequence[str] = (),
    reference_evidence: str | None = None,
) -> dict[str, Any]:
    """The attestation for increment `number`, from the records and the owner's values; raises to refuse."""
    root = Path(artifact_root)
    if not attested_by or not attested_by.strip():
        raise SourceRecordError("--attested-by is required: an unattested fact is not a pin")
    b = bundle_module.load(store_id, registry_root=registry_root)
    inc = increment.get(b, number)
    if inc.status != "candidate":
        raise SourceRecordError(
            f"{store_id}: increment {increment.directory_name(number)} is {inc.status!r}; the attestation is "
            "written only into a candidate, before the owner's acceptance digest binds it"
        )

    build = _record(store_id, "build", root)
    argv = build["argv"]
    observed = ((b.validation or {}).get("observed") or {}) if isinstance(b.validation, dict) else {}
    if (
        dbsnp_input_sha256 or reference_evidence is not None
        or _flag(argv, "--byte-genome") is not None or _flag(argv, "--dbsnp") is not None
        or (isinstance(observed, Mapping) and observed.get("format_version") == increment.CPRA_SOURCE_RECORD_VERSION)
    ):
        return _build_cpra_record(
            b, root, build, observed, attested_by=attested_by,
            variant_reference_sha256=variant_reference_sha256, reference_panel_sha256=reference_panel_sha256,
            dbsnp_input_sha256=dbsnp_input_sha256, reference_evidence=reference_evidence,
            ld_panel_digest=ld_panel_digest,
        )
    return _build_legacy_record(
        b, root, argv, observed, attested_by=attested_by, variant_reference_sha256=variant_reference_sha256,
        reference_panel_sha256=reference_panel_sha256, ld_panel_digest=ld_panel_digest,
    )


def _build_legacy_record(
    b: bundle_module.Bundle, root: Path, argv: Sequence[str], observed: Any, *,
    attested_by: str, variant_reference_sha256: str | None, reference_panel_sha256: str | None,
    ld_panel_digest: str | None,
) -> dict[str, Any]:
    store_id = b.store_id
    if not variant_reference_sha256 or not _SHA256_RE.fullmatch(variant_reference_sha256):
        raise SourceRecordError(
            "--variant-reference-sha256 must be the owner's attested sha256 (64 lowercase hex) of the "
            "Variant Reference the build read"
        )
    if not ld_panel_digest or not ld_panel_digest.strip():
        raise SourceRecordError(
            "--ld-panel-digest is required: the owner attests `opengwasdb ld-panel-digest PATH --ancestry …` "
            "for the panel completion read (opengwasdb#522)"
        )
    policy = _flag(argv, "--on-rsid-conflict")
    recorded_policy = (observed.get("rsid_conflicts") or {}).get("policy") if isinstance(observed, dict) else None
    if not policy or not recorded_policy:
        raise SourceRecordError(
            f"{store_id}: the rsID policy is not recorded twice: build argv --on-rsid-conflict {policy!r}, "
            f"validation.yaml observed.rsid_conflicts.policy {recorded_policy!r}"
        )
    if policy != recorded_policy:
        raise SourceRecordError(
            f"{store_id}: the rsID policy disagrees: build argv {policy!r}, validation.yaml {recorded_policy!r}"
        )
    default_assembly = _flag(argv, "--source-assembly")
    assembly = _effective_assembly(store_id, root, default_assembly)

    panel = _flag(argv, "--reference-panel")
    if panel is not None and (not reference_panel_sha256 or not _SHA256_RE.fullmatch(reference_panel_sha256)):
        raise SourceRecordError(
            f"{store_id}: the build took --reference-panel {panel}; give the owner's attested "
            "--reference-panel-sha256"
        )
    if panel is None and reference_panel_sha256:
        raise SourceRecordError(f"{store_id}: the build took no --reference-panel, so its digest is null")

    evidence: dict[str, Any] = {
        "rsid_conflict_policy": "records/build.json argv --on-rsid-conflict; validation.yaml "
                                "observed.rsid_conflicts.policy",
        "source_assembly": "effective assembly of every admitted row of work/analyses.tsv (its source_assembly, "
                           f"else build argv --source-assembly {default_assembly!r}), checked against "
                           "source_genome_build",
        "variant_reference_sha256": "owner attestation, for build argv --variant-reference "
                                    f"{_flag(argv, '--variant-reference')!r}",
        "reference_panel_sha256": (
            "build argv has no --reference-panel" if panel is None
            else f"owner attestation, for build argv --reference-panel {panel!r}"
        ),
    }
    if b.completes_own_store:
        found = _nearest_record(store_id, "complete", correction_records(store_id, root)[1])
        if found is None:
            raise SourceRecordError(f"{store_id}: no step record with an argv at "
                                    f"{paths.record_path(store_id, 'complete', root=root)}")
        complete, where = found
        evidence["ld_panel_digest"] = (
            f"owner attestation, for {_where(where, root, store_id)} argv --ld-panel "
            f"{_flag(complete['argv'], '--ld-panel')!r} --ancestry {_flag(complete['argv'], '--ancestry')!r}"
        )
    else:
        evidence["ld_panel_digest"] = "owner attestation"
    subsets, subset_evidence = _indexed_subsets(b, root)
    evidence["indexed_subsets"] = subset_evidence
    return {
        "rsid_conflict_policy": policy,
        "source_assembly": assembly,
        "variant_reference_sha256": variant_reference_sha256,
        "reference_panel_sha256": reference_panel_sha256 if panel is not None else None,
        "ld_panel_digest": ld_panel_digest,
        "indexed_subsets": subsets,
        "attested_by": attested_by,
        "evidence": evidence,
    }


def _record_object(value: object, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SourceRecordError(f"{where} must be a JSON object")
    return value


def _unique_flag(argv: Sequence[str], flag: str) -> str | None:
    found = [i for i, token in enumerate(argv) if token == flag or token.startswith(f"{flag}=")]
    if len(found) > 1:
        raise SourceRecordError(f"the Step Record gives {flag} twice")
    if not found:
        return None
    value = _flag(argv, flag)
    if not value or value.startswith("--"):
        raise SourceRecordError(f"the Step Record gives {flag} without a value")
    return value


def _finished_argv(record: Mapping[str, Any], command: str) -> list[str]:
    argv = record["argv"]
    if record.get("success") is not True or argv[1:2] != [command]:
        raise SourceRecordError(f"the published source needs a successful {command} Step Record")
    return argv


def _attested_inputs(values: Sequence[str]) -> dict[str, str]:
    inputs: dict[str, str] = {}
    for value in values:
        name, separator, digest = value.partition("=")
        if not separator:
            raise SourceRecordError("--dbsnp-input-sha256 takes dbsnp/FILE=SHA256")
        if name in inputs:
            raise SourceRecordError(f"--dbsnp-input-sha256 gave {name!r} twice")
        inputs[name] = digest
    return inputs


def _reference_digest(argv: Sequence[str], flag: str, supplied: str | None) -> str | None:
    recorded = _unique_flag(argv, flag)
    if recorded is not None and (supplied is None or not _SHA256_RE.fullmatch(supplied)):
        raise SourceRecordError(f"{flag} {recorded!r} needs the owner's attested {flag}-sha256")
    if recorded is None and supplied is not None:
        raise SourceRecordError(f"the build took no {flag}, so its digest is null")
    return supplied


def _published_cpra_source(b: bundle_module.Bundle, root: Path, observed: Any) -> dict[str, Any]:
    try:
        info = run_engine_json([
            "opengwasdb", "info", str(paths.store_path(b.store_id, root=root)), "--format", "json", "--fingerprint",
        ])
    except (OSError, ValueError) as exc:
        raise SourceRecordError(str(exc)) from exc
    version = increment.CPRA_SOURCE_RECORD_VERSION
    if (
        info.get("format_version") != version or info.get("primary_layout") != b.layout
        or info.get("completion_state") != "reference_completed" or info.get("reference_assembly") != "GRCh38"
    ):
        raise SourceRecordError(f"{b.store_id}: the CPRA attestation needs a Reference-Completed GRCh38 {version} {str(b.layout).capitalize()} release")
    if (
        info.get("store_id") != b.store_id or not isinstance(observed, Mapping)
        or observed.get("format_version") != version or not info.get("release_id")
        or observed.get("release_id") != info.get("release_id")
    ):
        raise SourceRecordError(f"{b.store_id}: published source release identity disagrees with the Validation Record")
    return info


def _cpra_reference_records(
    provenance: Mapping[str, Any], info: Mapping[str, Any], build: Sequence[str], complete: Sequence[str],
) -> str:
    genome, dbsnp = (_unique_flag(build, flag) for flag in ("--byte-genome", "--dbsnp"))
    complete_genome, complete_dbsnp = (_unique_flag(complete, flag) for flag in ("--byte-genome", "--dbsnp"))
    if not genome or not dbsnp or (genome, dbsnp) != (complete_genome, complete_dbsnp):
        raise SourceRecordError("Build and Completion must name the same --byte-genome and --dbsnp inputs")
    if _unique_flag(build, "--on-rsid-conflict") is not None:
        raise SourceRecordError("the CPRA Build record must declare dbSNP rather than --on-rsid-conflict")
    sequence = _record_object(provenance.get("reference_sequence"), "source provenance.reference_sequence")
    form = _record_object(info.get("cpra_normal_form"), "source cpra_normal_form")
    form_sequence = _record_object(form.get("sequence"), "source cpra_normal_form.sequence")
    if sequence.get("path") != genome or any(sequence.get(k) != form_sequence.get(k) for k in ("assembly", "digest")):
        raise SourceRecordError("the Build Byte Genome and the published CPRA reference sequence disagree")
    if provenance.get("variant_reference") != _unique_flag(build, "--variant-reference"):
        raise SourceRecordError("the Build Variant Reference and the published source declaration disagree")
    if "reference_panel" in provenance and provenance["reference_panel"] != _unique_flag(build, "--reference-panel"):
        raise SourceRecordError("the Build reference panel and published source declaration disagree")
    return dbsnp


def _commands(b: bundle_module.Bundle) -> tuple[str, str]:
    """The engine commands that build and complete a Store of the bundle's layout."""
    return ("build-dense-vcf", "complete-dense") if b.layout == "dense" else ("build-hybrid", "complete-hybrid")


def _corrected_completion(
    b: bundle_module.Bundle, root: Path, info: Mapping[str, Any], provenance: Mapping[str, Any],
    correction: Mapping[str, Any], searched: Sequence[Path],
) -> tuple[list[str], list[str], str, str]:
    """What stands for the Completion argv of a corrected Store whose Completion Step Record nothing kept.

    The published Completion provenance names the panel, bound to the accepted correction by the
    candidate fingerprint it recorded; the nearest `completion-validate.json` names the references
    the completed release was checked with. Returns a Completion argv made from the provenance, the
    reference argv, and how each was found.
    """
    candidate = correction.get("candidate") if isinstance(correction.get("candidate"), Mapping) else {}
    followed = _followed_post_additions(b.store_id, root, info, provenance, correction, candidate)
    record = _record_object(provenance.get("completion"), "source Completion provenance")
    panel, ancestry = record.get("ld_panel_path"), record.get("ancestry")
    if not isinstance(panel, str) or not panel or not isinstance(ancestry, str) or not ancestry:
        raise SourceRecordError(f"{b.store_id}: the published Completion provenance names no LD panel path and ancestry")
    validated = _nearest_record(b.store_id, "completion-validate", searched)
    if validated is None:
        raise SourceRecordError(
            f"{b.store_id}: no complete.json or completion-validate.json in {', '.join(map(str, searched))}, so "
            "nothing records the references the completed release was read with")
    complete = ["opengwasdb", _commands(b)[1], "--ld-panel", panel, "--ancestry", ancestry]
    kept = ", ".join(map(str, searched))
    return complete, list(validated[0]["argv"]), f"completion-validate argv ({validated[1]})", (
        f"no complete.json is kept in {kept} (a correction keeps none); the published Completion provenance "
        f"(ld_panel_path {panel!r}, ancestry {ancestry!r}), bound to records/correction.json by its candidate "
        "fingerprint" + (f", through the post additions archived at {', '.join(followed)}" if followed else "")
    )


def _followed_post_additions(
    store_id: str, root: Path, info: Mapping[str, Any], provenance: Mapping[str, Any],
    correction: Mapping[str, Any], candidate: Mapping[str, Any],
) -> list[str]:
    """Bind the published Store to its correction's candidate through each ADR 0044 addition since.

    An addition adds files to the corrected Store, so its fingerprint is no longer the
    candidate's. Each one is recorded in the completion register record (`post_additions`) with
    the archive of the Store it added to (that record's `replaced_archive`), whose own register
    record is the publication before it. Walked back until the archived Store is the correction's
    candidate by fingerprint, each addition must have added only ADR 0044's steps, kept the
    release, and left the Completion provenance as it was. Returns the archives walked.
    """
    from ogstores import post_additions  # noqa: PLC0415 (only a corrected Store needs it)

    fingerprint, walked = info.get("fingerprint"), []
    register_record = _read_json(paths.records_dir(store_id, root=root) / f"{COMPLETION_REGISTER_STEP}.json") or {}
    completion = provenance.get("completion")
    while fingerprint != candidate.get("fingerprint"):
        additions = register_record.get("post_additions") or []
        last = additions[-1] if additions and isinstance(additions[-1], Mapping) else None
        archive = register_record.get("replaced_archive")
        if last is None or not archive or last.get("replaced_archive") != archive:
            raise SourceRecordError(
                f"{store_id}: the published Store's fingerprint {fingerprint} is not the candidate "
                f"fingerprint {candidate.get('fingerprint')} its correction recorded, and no recorded post "
                f"addition{' since ' + walked[-1] if walked else ''} leads to it, so its provenance is not the "
                "correction's")
        steps = [str(name) for name in last.get("steps") or []]
        if (wrong := post_additions.recorded_steps_error(steps)) is not None:
            raise SourceRecordError(f"{store_id}: the post addition archived at {archive} ran {wrong}")
        try:
            before = run_engine_json([
                "opengwasdb", "info", str(Path(archive) / "store.opengwasdb"), "--format", "json", "--fingerprint"])
        except (OSError, ValueError) as exc:
            raise SourceRecordError(f"{store_id}: the Store archived at {archive} cannot be read: {exc}") from exc
        if not (last.get("release_id") == info.get("release_id") == before.get("release_id")):
            raise SourceRecordError(
                f"{store_id}: the post addition archived at {archive} did not keep the release "
                f"{info.get('release_id')!r} (it added to {before.get('release_id')!r}, recorded "
                f"{last.get('release_id')!r})")
        if (before.get("provenance") or {}).get("completion") != completion:
            raise SourceRecordError(
                f"{store_id}: the Store archived at {archive} has other Completion provenance than the published "
                "one, so the post addition did not keep the correction's completion")
        register_record = _read_json(Path(archive) / "records" / f"{COMPLETION_REGISTER_STEP}.json") or {}
        if register_record.get("correction") != correction:
            raise SourceRecordError(
                f"{store_id}: the register record archived at {archive} does not name the correction the "
                "published Store carries")
        fingerprint = before.get("fingerprint")
        walked.append(str(archive))
    return walked


def _cpra_panel_digest(provenance: Mapping[str, Any], complete: Sequence[str], attested: str | None) -> str:
    record = _record_object(provenance.get("completion"), "source Completion provenance")
    panel = _unique_flag(complete, "--ld-panel")
    ancestry = _unique_flag(complete, "--ancestry")
    digest = record.get("ld_panel_digest")
    if (
        not panel or not ancestry or record.get("ld_panel_path") != panel or record.get("ancestry") != ancestry
        or not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest)
    ):
        raise SourceRecordError("the Completion Step Record and the published LD panel provenance disagree")
    if attested is not None and attested != digest:
        raise SourceRecordError("the attested LD panel digest disagrees with the published Completion digest")
    return digest


def cpra_naming_identity(provenance: Mapping[str, Any]) -> dict[str, Any]:
    """The dbSNP input identity, apart from the names this Variant Index holds."""
    naming = _record_object(provenance.get("dbsnp"), "source provenance.dbsnp")
    identity = {key: naming.get(key) for key in ("build", "reference", "table")}
    for name in ("vcf", "merged"):
        identity[f"{name}_sha256"] = _record_object(naming.get(name), f"source provenance.dbsnp.{name}").get("sha256")
    return identity


def _check_recorded_physical_pins(provenance: Mapping[str, Any], record: Mapping[str, Any]) -> None:
    pins = provenance.get("build_inputs")
    if pins is None:
        return
    pins = _record_object(pins, "source provenance.build_inputs")
    for key in ("variant_reference_sha256", "reference_panel_sha256", "dbsnp_inputs"):
        if key in pins and key in record and pins[key] != record[key]:
            raise SourceRecordError(f"the attested {key} disagrees with the published Build provenance")


def _published_assembly(
    b: bundle_module.Bundle, root: Path, argv: Sequence[str], info: Mapping[str, Any],
) -> str:
    """The one assembly of a Hybrid's published rows, which must be the release's own."""
    assembly = _effective_assembly(b.store_id, root, _unique_flag(argv, "--source-assembly"), canonical=True)
    if assembly != info["reference_assembly"]:
        raise SourceRecordError(f"the effective source assembly {assembly} differs from the published reference assembly")
    return assembly


def _build_cpra_record(
    b: bundle_module.Bundle, root: Path, build: Mapping[str, Any], observed: Any, *,
    attested_by: str, variant_reference_sha256: str | None, reference_panel_sha256: str | None,
    dbsnp_input_sha256: Sequence[str], reference_evidence: str | None, ld_panel_digest: str | None,
) -> dict[str, Any]:
    errors = increment.eligibility_errors(b)
    if errors:
        raise SourceRecordError("\n".join(errors))
    if not reference_evidence or not reference_evidence.strip():
        raise SourceRecordError("--reference-evidence must identify the evidence for the owner's attested Build pins")
    if b.layout == "dense" and (variant_reference_sha256 is not None or reference_panel_sha256 is not None):
        raise SourceRecordError(
            f"{b.store_id}: a Dense Store's Increment is pinned by the Store's own Variant Axis, so its attestation "
            "takes no --variant-reference-sha256 or --reference-panel-sha256 (opengwasdb ADR 0125 §5)")
    build_command, complete_command = _commands(b)
    argv = _finished_argv(build, build_command)
    correction, searched = correction_records(b.store_id, root)
    found = _nearest_record(b.store_id, "complete", searched)
    if found is None and correction is None:
        _record(b.store_id, "complete", root)  # refuses, naming records/complete.json
    info = _published_cpra_source(b, root, observed)
    provenance = _record_object(info.get("provenance"), "published source provenance")
    if found is not None:
        complete = _finished_argv(found[0], complete_command)
        reference_argv, reference_where = complete, f"Completion argv ({_where(found[1], root, b.store_id)})"
        panel_evidence = f"matched to the Completion Step Record {_where(found[1], root, b.store_id)}"
    else:
        complete, reference_argv, reference_where, panel_evidence = _corrected_completion(
            b, root, info, provenance, correction, searched)
    dbsnp = _cpra_reference_records(provenance, info, argv, reference_argv)
    subsets, subset_evidence = _indexed_subsets(b, root)
    attestation = f"owner attestation, {reference_evidence.strip()}"
    source_evidence = "opengwasdb info --format json --fingerprint of the published source"
    record = {
        "format_version": info["format_version"],
        "store_id": info["store_id"],
        "release_id": info["release_id"],
        "source_fingerprint": info.get("fingerprint"),
        "cpra_normal_form": info.get("cpra_normal_form"),
        "dbsnp": cpra_naming_identity(provenance),
        "dbsnp_inputs": _attested_inputs(dbsnp_input_sha256),
        "ld_panel_digest": _cpra_panel_digest(provenance, complete, ld_panel_digest),
        "indexed_subsets": subsets,
        "attested_by": attested_by,
        "evidence": {
            **dict.fromkeys(("format_version", "store_id", "release_id", "source_fingerprint", "cpra_normal_form",
                             "dbsnp"), source_evidence),
            "dbsnp_inputs": f"{attestation}; Build and {reference_where} --dbsnp {dbsnp!r}",
            "ld_panel_digest": f"{source_evidence}; {panel_evidence}",
            "indexed_subsets": subset_evidence,
        },
    }
    if b.layout != "dense":  # a Dense Increment is placed on the Store's own axis, whatever its sources' assembly
        record |= {
            "source_assembly": _published_assembly(b, root, argv, info),
            "variant_reference_sha256": _reference_digest(argv, "--variant-reference", variant_reference_sha256),
            "reference_panel_sha256": _reference_digest(argv, "--reference-panel", reference_panel_sha256),
        }
        record["evidence"] |= {
            "source_assembly": "effective assembly of every admitted work/analyses.tsv row against source_genome_build",
            "variant_reference_sha256": f"{attestation}; Build argv --variant-reference {_flag(argv, '--variant-reference')!r}",
            "reference_panel_sha256": f"{attestation}; Build argv --reference-panel {_flag(argv, '--reference-panel')!r}",
        }
    _check_recorded_physical_pins(provenance, record)
    errors = increment.cpra_source_record_errors(record, f"{b.store_id}: {increment.SOURCE_RECORD_FILE}", b.layout)
    if errors:
        raise SourceRecordError("\n".join(errors))
    return record


def write_source_record(store_id: str, number: int, *, registry_root: Path | str, **kwargs: Any) -> Path:
    """Write the attestation into increment `number`, atomically, and return its path."""
    record = build_source_record(store_id, number, registry_root=registry_root, **kwargs)
    b = bundle_module.load(store_id, registry_root=registry_root)
    inc = increment.get(b, number)
    target = inc.root / increment.SOURCE_RECORD_FILE
    if record.get("format_version") == increment.CPRA_SOURCE_RECORD_VERSION:
        if inc.status != "candidate":
            raise SourceRecordError(f"{store_id}: the Increment Bundle is no longer a candidate")
        try:
            paths.require_unlinked_stage_path(target, Path(registry_root))
        except paths.StageIsolationError as exc:
            raise SourceRecordError(str(exc)) from exc
    register.write_text_atomically(json.dumps(record, indent=2, sort_keys=True) + "\n", target)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("store_id")
    parser.add_argument("--increment", type=int, required=True, help="the open increment's number")
    parser.add_argument("--attested-by", help="the owner who attests these facts")
    parser.add_argument("--variant-reference-sha256", help="the attested sha256 of the Variant Reference read")
    parser.add_argument("--ld-panel-digest", help="the attested digest of the LD panel completion read")
    parser.add_argument("--reference-panel-sha256", help="the attested sha256, when the build took one")
    parser.add_argument("--dbsnp-input-sha256", action="append", default=[], metavar="dbsnp/FILE=SHA256",
                        help="for 0.4.0, repeat for each attested dbSNP file the Build consumed")
    parser.add_argument("--reference-evidence", help="for 0.4.0, identify evidence for the attested Build inputs")
    parser.add_argument("--registry-root", default=str(bundle_module.REPO_ROOT / "stores"))
    parser.add_argument("--artifact-root", help="default: the deployment's Artifact Root")
    args = parser.parse_args(argv)
    try:
        written = write_source_record(
            args.store_id, args.increment,
            registry_root=args.registry_root,
            artifact_root=args.artifact_root or paths.artifact_root(),
            attested_by=args.attested_by,
            variant_reference_sha256=args.variant_reference_sha256,
            ld_panel_digest=args.ld_panel_digest,
            reference_panel_sha256=args.reference_panel_sha256,
            dbsnp_input_sha256=args.dbsnp_input_sha256,
            reference_evidence=args.reference_evidence,
        )
    except (SourceRecordError, increment.IncrementError) as exc:
        print(f"source-record: {exc}; nothing was written", file=sys.stderr)
        return 1
    print(f"source-record: wrote {written}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
