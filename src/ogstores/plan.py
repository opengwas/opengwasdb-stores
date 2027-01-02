"""The seam: a Release Bundle in, a sequence of `opengwasdb` argv out.

    plan(bundle) -> [Step(name, argv, inputs, outputs)]

A pure function. It reads `build.yaml` and `release.yaml`; it opens no Store,
reads no `analyses.tsv` row, and performs no I/O beyond path construction, so
it is deterministic and testable by string comparison.

Dispatch is a table keyed on the `opengwasdb` subcommand, because the
subcommand is what actually determines the argv shape. `(layout,
completion_state)` is validated as a supported pair and selects the default
subcommand, but it does not select code: a bundle naming `build-ragged-besd`
gets the BESD argv shape whatever else it declares.

`build.options` keys are `opengwasdb` flag names rendered verbatim -- this
module never interprets one (ADR 0023). The only arguments it composes are the
registry's own facts: the Store Release's single `OGS-` identity, the declared
Association Coverage for a Ragged build (ADR 0040), the derived build manifest
path, and artifact paths. The same `OGS-` id is passed as both
the `opengwasdb` Store identity and Release identity; Store Family is not read
by the planner (issue #129). The artifact root those paths hang from is
deployment configuration, resolved by `paths.artifact_root()` and passed in;
`plan()` never reads it from a Build Recipe (issue #126).

The build manifest is derived, not authored: `manifest.py` writes it and
the workflow builds it first, so an `exclude_from_build` audit row never reaches
`opengwasdb` (ADR 0025).

`post` keys that are identical across every Release are defaults rather than
restated values; see `POST_DEFAULTS` (issue #128).

A Build Recipe may declare an optional `variant_reference` pre-build block for
the Dense-VCF and Hybrid builders. When declared, `plan()` prepends an
`extract-variant-reference` Step ahead of the build and appends the declared
artifact to the build step's inputs. The declared destination must equal the
build option's `--variant-reference` path, and existence is a runtime fact: the
planner stays pure and never touches the filesystem (#145/#147).

A Build Recipe may also declare optional named `indexed_subsets` (stores #209).
Each declaration carries a subset `name`, the maintained `resource_id`, the
resolved `variant_list` path and `reference_assembly` it uses. `plan()` emits one
`build-indexed-subset` Step per declaration, after the Store and its inline
index steps exist and before `overview` and `validate`, so overview reports the
subset and validate audits it. `plan()` never opens the resource or the variant
list; the release entry point verifies the maintained resource at run time
(`ogstores.resources`). Ragged releases reject any declaration rather than
silently dropping it.

A `reference_completed` release with no `derived_from` completes its own
Store under its id (ADR 0037). `plan()` returns two phases: the build phase,
exactly what the same bundle plans as `observed_only`, then the completion
phase, `complete` from the id's published Store into its staged Store
followed by the declared post steps under `completion-` record names, and
last the Observed-View Check, which gates the replacement of the published
Store. A Ragged release's check also takes the LD panel and ancestry its
`complete` block declares. A two-id child (`derived_from`) plans as before.

A bundle that carries its recorded regions (`sidecars/sparse_regions.tsv`,
`bundle.SPARSE_REGIONS_SIDECAR`) is built inside them: the table's staged copy
is passed as `--regions` to `build-ragged-ssf`, which writes it into the Store
as `regions.tsv` (opengwas/opengwasdb#430, issue #459). Completion then reads
that file from the Store and is given no flag of its own. Whether the bundle
carries one is a fact `load()` recorded, so `plan()` stays a pure function of
its Bundle, and the path is the release's own `work/` copy
(`paths.regions_table_path`), which the workflow stages from the bundle's bytes
as it stages the derived build manifest and a carried Column Map. A bundle
without one plans with no `--regions`, as every committed bundle did before
#459.

This is the only place in the repository that knows how to invoke
`opengwasdb`, which is why the Snakefile's rules and the master list's
`build_command` are two renderings of one thing and cannot disagree.

See docs/spec/store-release-workflow.md and ADRs 0022, 0023, 0024.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ogstores import besd_sources, paths, release_identity
from ogstores.bundle import (
    CLUMP_LD_STORE_FLAGS,
    INDEXED_SUBSETS_KEY,
    INDEXED_SUBSET_LAYOUTS,
    INDEXED_SUBSET_NAME_RE,
    INDEXED_SUBSET_REQUIRED_KEYS,
    INDEXED_SUBSET_RESERVED_OPTION_KEYS,
    Bundle,
    ColumnMapBinding,
    NOT_IMPUTED_SIDECAR,
    SPARSE_REGIONS_SIDECAR,
    clump_ld_store_mapping_problems,
    column_map_binding,
    declared_reference_pins,
    indexed_subset_step_name,
    is_valid_indexed_subset_name,
    normalize_option_key,
    not_imputed_agreement,
    reserved_options,
    unrenderable_options,
)


BUILD_PHASE: str = "build"
COMPLETION_PHASE: str = "completion"


@dataclass(frozen=True)
class Step:
    """One executable opengwasdb step with explicit argv, inputs, and outputs.

    `phase` is `build` for every step a release planned before ADR 0037,
    a two-id child's `complete` included, and `completion` for the second
    phase of a release that completes its own Store. `published_store_arg`
    is the argv index of the token naming that release's published Store,
    which a completion-phase step reads while it writes the staged one: the
    two tokens are the same canonical path, so staging is told which one to
    leave alone (`run.rewrite_argv_for_staging`). It is None for every step
    that names only the Store it writes.

    `reference_inputs` is the subset of `inputs` supplied by the recipe's
    CPRA reference pins and LD Store mappings. The workflow schedules them
    alongside the records that stand for produced artifacts.

    `evidence_rule` is None as `plan` returns a Step. The release workflow
    binds a gated completion's sequence to its rule
    (`release_identity.bind_evidence`), and `run.execute_step` then records
    the evidence acceptance requires (#627).
    """

    name: str
    argv: list[str]
    inputs: list[Path]
    outputs: list[Path]
    phase: str = BUILD_PHASE
    published_store_arg: int | None = None
    reference_inputs: tuple[Path, ...] = ()
    evidence_rule: str | None = None


@dataclass(frozen=True)
class IndexedSubsetDeclaration:
    """One declared Indexed Variant Subset, resolved from a Build Recipe.

    Pure data: `plan()` builds the Step from it and never opens `variant_list`
    or the `resource_id` declaration. The checksum is optional provenance the
    runtime verifier cross-checks against the maintained resource.
    """

    name: str
    resource_id: str
    variant_list: Path
    reference_assembly: str
    checksum: str | None
    options: dict[str, Any]


#: The engine's in-place Clumps command (opengwasdb ADR 0106, spec §18.1): one command
#: for every layout, planned as `rho` is (#526).
CLUMP_COMMAND: str = "clump"


@dataclass(frozen=True)
class CommandSpec:
    """How one `opengwasdb` subcommand is invoked, and what may follow it.

    `name` is the label used in post-step policy errors. `positionals` and
    `inputs` are drawn from a fixed token vocabulary resolved by `_resolve`.
    `check_options` names the completion options the Observed-View Check is
    given too, rendered as `complete` renders them, when the release completes
    its own Store; a `complete` block must declare each.
    """

    phase: str
    name: str
    positionals: tuple[str, ...]
    inputs: tuple[str, ...]
    identity: bool = True
    analyses_flag: bool = False
    #: Takes `--column-map PATH|NAME` (opengwasdb ADR 0063): the build commands
    #: that read source files through a Column Map. A completion reads no source.
    column_map: bool = False
    #: Takes `--regions TABLE` from the table the bundle records when it carries
    #: one (`bundle.SPARSE_REGIONS_SIDECAR`, opengwas/opengwasdb#430, issue #459):
    #: a builder that keeps each Analysis's own regions in the Store it writes.
    #: Only `build-ragged-ssf` does, and no Bundle field supplies the table.
    regions_table: bool = False
    top_hits_cmd: str | None = None
    #: The build command writes the Top-Hit Index itself (opengwasdb#312), so a
    #: declared `top_hits` plans no standalone step after it. `build-dense-vcf`
    #: does; a command with a `top_hits_cmd` and no inline index (Ragged SSF)
    #: plans the step. The standalone `build-dense-top-hits` is run by hand to add
    #: an index to an existing Dense Store (docs/spec/store-release-workflow.md).
    top_hits_inline: bool = False
    rho_cmd: str | None = None
    overview_cmd: str | None = None
    check_options: tuple[str, ...] = ()
    #: Options whose declared path the command reads as material input: the
    #: path is one of the step's `inputs`, so a gated completion binds its
    #: content (#627). Each is passed at most once, and a `complete` block
    #: must declare those `required_path_options` also names. Unlike
    #: `reference_inputs` they are not scheduled on.
    path_options: tuple[str, ...] = ()
    required_path_options: tuple[str, ...] = ()


#: The Ragged SSF builder (see its `CommandSpec` below). It is the only command
#: that takes `--regions`, so the run-time capability guard probes this one's
#: help (#459).
RAGGED_SSF_COMMAND: str = "build-ragged-ssf"


COMMANDS: dict[str, CommandSpec] = {
    "build-dense-vcf": CommandSpec(
        phase="build",
        name="dense",
        positionals=("analyses", "store"),
        inputs=("analyses",),
        column_map=True,
        top_hits_cmd="build-dense-top-hits",
        top_hits_inline=True,
        rho_cmd="build-dense-rho",
        overview_cmd="regenerate-overview",
    ),
    # Hybrid builds top-hit indexes inline during build-hybrid; its Rho Matrix is built in
    # the Dense Component by `build-dense-rho <hybrid release>` (#529, opengwasdb#496).
    "build-hybrid": CommandSpec(
        phase="build",
        name="hybrid",
        positionals=("analyses", "store"),
        inputs=("analyses",),
        column_map=True,
        rho_cmd="build-dense-rho",
        overview_cmd="regenerate-overview",
    ),
    RAGGED_SSF_COMMAND: CommandSpec(
        phase="build",
        name="ragged-ssf",
        positionals=("analyses", "source", "store"),
        inputs=("analyses",),
        # The bundle's recorded regions, when it carries them, so the Store
        # keeps them as `regions.tsv` and completion reads them with no flag of
        # its own (#459, opengwas/opengwasdb#430).
        regions_table=True,
        top_hits_cmd="build-ragged-top-hits",
    ),
    # BESD builds top-hit indexes inline, and takes analyses as a flag not a positional.
    "build-ragged-besd": CommandSpec(
        phase="build",
        name="ragged-besd",
        positionals=("besd_prefix", "store"),
        inputs=("besd_files", "analyses"),
        analyses_flag=True,
    ),
    # Every completion command builds top-hit indexes inline.
    "complete-dense": CommandSpec(
        phase="complete",
        name="dense-completed",
        positionals=("parent_store", "store"),
        inputs=("parent_store",),
        identity=False,
        rho_cmd="build-dense-rho",
        overview_cmd="regenerate-overview",
    ),
    "complete-hybrid": CommandSpec(
        phase="complete",
        name="hybrid-completed",
        positionals=("parent_store", "store"),
        inputs=("parent_store",),
        identity=False,
        rho_cmd="build-dense-rho",
        overview_cmd="regenerate-overview",
        # The LD panel root its Dense Component is completed from, and the
        # Analyses it leaves Observed-Only (opengwasdb #579), when declared (#627).
        path_options=("ld-panel", "not-imputed"),
        required_path_options=("ld-panel",),
    ),
    # The Ragged Observed-View Check rebuilds the regions completion retained
    # from the same LD panel, and is refused without it. Neither command needs
    # the ancestry (`complete-ragged` defaults it to EUR), but a completing
    # Ragged bundle must declare it, so that a silent default cannot complete
    # a non-EUR Store against the wrong panel; the check then cross-checks it
    # against the completed Store's record. Neither is given the regions: the
    # build recorded them in the Store, and completion and the check read them
    # from there (#459, opengwas/opengwasdb#430).
    "complete-ragged": CommandSpec(
        phase="complete",
        name="ragged-completed",
        positionals=("parent_store", "store"),
        inputs=("parent_store",),
        identity=False,
        check_options=("ld-panel", "ancestry"),
    ),
}

# Build-phase layouts that accept `--variant-reference`, and the single build
# command each may run, and therefore may be preceded by an
# `extract-variant-reference` pre-build step (#145/#147/#148).
VARIANT_REFERENCE_LAYOUT_COMMANDS: dict[str, str] = {
    "dense": "build-dense-vcf",
    "hybrid": "build-hybrid",
}
VARIANT_REFERENCE_COMMANDS: frozenset[str] = frozenset(VARIANT_REFERENCE_LAYOUT_COMMANDS.values())

# The optional Build Recipe block that declares the pre-stage, and the keys it
# may use to name the destination path. A bare string is also accepted as
# shorthand for `{output: <string>}`.
VARIANT_REFERENCE_BLOCK_KEYS: tuple[str, ...] = ("variant_reference", "variant-reference")
VARIANT_REFERENCE_OUTPUT_KEYS: tuple[str, ...] = ("output", "path", "output_path", "output-path")

# Optional named Indexed Variant Subset declarations (#209). Each declaration
# becomes one `build-indexed-subset` Step after the Store exists and before
# overview and validation, so overview reports the subset and validate audits
# it. `plan()` resolves no resource: the declaration records the concrete
# `variant_list` path and `reference_assembly` it uses (bundle.INDEXED_SUBSET_*),
# and the release entry point verifies the maintained resource at run time
# (`ogstores.resources`) so the planner stays a pure function.
INDEXED_SUBSET_COMMAND: str = "build-indexed-subset"
INDEXED_SUBSET_OPTIONS_KEY: str = "options"
INDEXED_SUBSET_CHECKSUM_KEY: str = "checksum"
_SHA256_RE: re.Pattern[str] = re.compile(r"\A[0-9a-fA-F]{64}\Z")

DEFAULT_COMMANDS: dict[tuple[str, str], str] = {
    ("dense", "observed_only"): "build-dense-vcf",
    ("hybrid", "observed_only"): "build-hybrid",
    ("ragged", "observed_only"): RAGGED_SSF_COMMAND,
    ("dense", "reference_completed"): "complete-dense",
    ("hybrid", "reference_completed"): "complete-hybrid",
    ("ragged", "reference_completed"): "complete-ragged",
}

# Association Coverage is a build input (opengwas/opengwasdb#298, ADR 0040): the
# Ragged builders require `--association-coverage`, because the same command
# builds a cis-eQTL release, a significant-signals metabolite release and a
# genome-wide one, and no file in the source says which of them it was given.
# The value is the release's own declaration in `release.yaml` -- never a Build
# Recipe option, which would make a change to it a new Store Release (ADR 0004)
# -- so `plan()` composes the flag exactly as it composes the identity ones.
ASSOCIATION_COVERAGE_FLAG: str = "association-coverage"
RAGGED_BUILD_COMMANDS: frozenset[str] = frozenset({RAGGED_SSF_COMMAND, "build-ragged-besd"})
# Every builder requires `--admission-record DIR` and writes nothing without it
# (opengwas/opengwasdb#357, ADR 0072; #428). The record lists what each Analysis
# examined, admitted and dropped. The builder has no default beside its
# destination on purpose: the build writes `store.opengwasdb.partial`, which
# publication renames, and a record beside it would stay behind as
# `store.opengwasdb.partial.admission`, beside no Store. So `plan()` names the
# Store's final path, `paths.admission_record_path`, on every build-phase step,
# and refuses a recipe option rendering the same flag, which the CLI would take
# last. A completion writes no record and names none.
ADMISSION_RECORD_FLAG: str = "admission-record"
# The Dense and Hybrid builders take `--association-coverage` too, but `gwas`
# is the only value a layout with a cell for every (variant, Analysis) can
# carry, so it is their default and their only accepted value
# (`bundle.check()` refuses a Dense or Hybrid bundle declaring another). Their
# argv names no flag: the default is the declaration, and adding a token that
# never changes argv would only rewrite the records of Stores already
# published. A completion reads its parent Store's coverage, and names none.

# Post-processing keys that are identical across every committed Release Bundle,
# so a Build Recipe states only the ones it chooses differently from these
# (issue #128). An explicit value in the recipe still wins.
#
# `top_hits` and `overview` are deliberately absent: both vary per Release, and
# `overview` is a real per-layout choice -- Ragged's closed Store envelope
# excludes `overview.html`, so defaulting it on would silently re-enable a step
# the planner then refuses (commit 6092fee, "Reject overviews for Ragged store
# releases").
POST_DEFAULTS: dict[str, Any] = {
    "rho": False,
    "clumps": False,
    "validate": True,
}

# A release that completes its own Store (ADR 0037) is published twice under
# one id, so each phase ends in its own `register`. The completion phase's
# records are named apart from the build phase's, and both sets stay in
# `records/` after the swap: a later run then finds every record and does
# nothing, and a failed completion leaves the build phase's records as they
# were. Its first step keeps the name `complete`, so `register` still
# accepts a resume substitution (`complete-dense-resume`, `complete-hybrid-resume`) for it.
COMPLETION_STEP_PREFIX: str = "completion-"
#: The post keys a release that completes its own Store plans in its completion phase only.
COMPLETION_PHASE_POST_KEYS: frozenset[str] = frozenset(
    {"rho", "clumps", "ld_stores", "ld_stores_y", "ld_stores_mt", "unassigned_ancestry"}
)
REGISTER_STEPS: dict[str, str] = {
    BUILD_PHASE: "register",
    COMPLETION_PHASE: f"{COMPLETION_STEP_PREFIX}register",
}


def _refuse_release_id_option(bundle: Bundle, options: Mapping[str, Any], block: str) -> None:
    """`--release-id` is `release_identity`'s alone: an option that set it would pass a second (#627)."""
    overridden = reserved_options(options, ("release-id",))
    if overridden:
        raise ValueError(
            f"Bundle {bundle.store_id}: build.{block}.options must not set {overridden}; the release_id "
            f"is allocated by the registry (declare `{release_identity.REVISION_KEY}` for a fresh one)"
        )


# The completed Store keeps the Store identity it inherits from its source,
# the id, and takes a release identity of its own (opengwasdb ADR 0011),
# following the Hybrid Dense Component's `<store-id>-dense`. Every
# `--release-id` comes from `release_identity`, which owns the identities
# and the collision check (#627).
COMPLETED_RELEASE_SUFFIX: str = release_identity.COMPLETED_RELEASE_SUFFIX
# Only the layouts the Observed-View Check can compare complete their own
# Store; any other would keep needing a two-id child (ADR 0037).
SINGLE_ID_COMPLETION_LAYOUTS: frozenset[str] = frozenset({"dense", "hybrid", "ragged"})
# The Observed-View Check compares the published Store with the staged
# completed one before the completion phase publishes (ADR 0037, Decision 2).
# Its seed is one fixed default for every release, the ADR's benchmark seed,
# so each verdict is reproducible from its record; it is not a `build.yaml`
# option. The verdict is written under the release's work directory, not in
# `records/`, and the step's record holds it as the command's stdout.
OBSERVED_VIEW_CHECK_COMMAND: str = "check-observed-view"
OBSERVED_VIEW_CHECK_STEP: str = "completion-observed-view-check"
OBSERVED_VIEW_CHECK_SEED: int = 20261021
OBSERVED_VIEW_CHECK_N_RANDOM: int = 1000
OBSERVED_VIEW_VERDICT_FILENAME: str = "observed-view-check.json"

# The regions a Ragged build records in the Store (opengwas/opengwasdb#430,
# issue #459). The table is the bundle's recorded regions
# (`bundle.SPARSE_REGIONS_SIDECAR`), copied byte for byte to the release's
# `work/` directory and named there; the engine reads its `analysis_id,
# region_kind, chromosome, start, end, source_genome_build` columns by name out
# of the header, so the registry re-renders nothing. The build keeps it in the
# Store as `regions.tsv`, and completion and the Observed-View Check read it
# from there, so neither takes a flag. A recipe that rendered the same flag
# could duplicate or contradict the table, so `plan()` refuses it, and the
# run-time capability guard (`resources.verify_regions_for_releases`) refuses a
# runtime whose `build-ragged-ssf` does not take it.
REGIONS_FLAG: str = "regions"
# The Analyses a Hybrid completion leaves Observed-Only (opengwasdb #579, #618). A
# bundle that carries them (`bundle.NOT_IMPUTED_SIDECAR`, bound in build.yaml) gives
# its completion phase the staged copy (`paths.not_imputed_path`) as this flag, the
# same path from any checkout; the build phase is planned as if it carried nothing.
NOT_IMPUTED_FLAG: str = "not-imputed"


def completion_step_name(name: str) -> str:
    """The record name a build-phase step's counterpart takes in the completion phase."""
    return f"{COMPLETION_STEP_PREFIX}{name}"


def release_register(bundle: Bundle) -> str:
    """The register record that finishes a release: its last phase's (ADR 0037)."""
    return REGISTER_STEPS[COMPLETION_PHASE if bundle.completes_own_store else BUILD_PHASE]


def planned_before_admission_record(
    argv: Sequence[str], store_id: str, artifact_root: Path | str
) -> list[str] | None:
    """`argv` as a build step was planned before #428: without its composed `--admission-record` pair.

    A Store published before #428 has a `build` record that names no
    Admission record, while `plan()` now composes one. The flag only says where
    the builder writes its side record; the Store's data does not depend on
    it. So the amendment check and `register` accept a record equal to this
    argv (ADR 0037, amended by #428). None unless `argv` names the pair exactly
    once, at the path `plan()` composes for `store_id` under `artifact_root`:
    only the registry's own pair is ever set aside, never a path a record put
    somewhere else. A record that names any Admission record is compared whole.
    """
    flag = f"--{ADMISSION_RECORD_FLAG}"
    positions = [index for index, token in enumerate(argv) if token == flag or token.startswith(f"{flag}=")]
    if len(positions) != 1:
        return None
    index = positions[0]
    composed = str(paths.admission_record_path(store_id, root=artifact_root))
    if argv[index] != flag or index + 1 >= len(argv) or argv[index + 1] != composed:
        return None
    return [*argv[:index], *argv[index + 2:]]


def render_options(options: dict[str, Any] | None) -> list[str]:
    """Render an options dict into CLI argv tokens without interpretation (ADR 0023).

    Preserves option keys exactly as declared apart from adding the leading '--'.
    Booleans are rendered as bare flags: True -> `--<key>`, False -> `--no-<key>`.
    List-valued options repeat the flag for each item.
    """
    if not options:
        return []
    argv: list[str] = []
    for key, value in options.items():
        if value is None:
            continue
        raw_key = normalize_option_key(key)
        flag = f"--{raw_key}"
        if isinstance(value, bool):
            argv.append(flag if value else f"--no-{raw_key}")
        elif isinstance(value, (list, tuple)):
            for item in value:
                argv.extend([flag, str(item)])
        else:
            argv.extend([flag, str(value)])
    return argv


def _resolve_artifact_root(artifact_root: Path | str | None = None) -> Path:
    """Determine the artifact root for path construction.

    The Build Recipe no longer carries an artifact root: it is deployment
    configuration (issue #126). Callers pass the root resolved by
    `paths.artifact_root()`; without one, fall back to the built-in default so
    `plan()` remains a pure function of its inputs.
    """
    if artifact_root is not None:
        return Path(artifact_root)
    return paths.DEFAULT_ARTIFACT_ROOT


def _besd_source(bundle: Bundle) -> tuple[Path | None, list[Mapping[str, str]] | None]:
    """The BESD prefix or the file sets `release.yaml:source_snapshot` records (`besd_sources`).

    BESD files are a fixed build input that lives outside the artifact root,
    so their location is a bundle fact frozen when the bundle was generated,
    not a path derived from the artifact layout.
    """
    snapshot = bundle.release.get("source_snapshot")
    options = (bundle.build.get("build") or {}).get("options") or {}
    if problems := besd_sources.problems(snapshot, options):
        raise ValueError(f"Bundle {bundle.store_id}: {'; '.join(problems)}")
    sets = besd_sources.file_sets(snapshot)
    return (Path(snapshot[besd_sources.PREFIX_KEY]), None) if sets is None else (None, sets)


def path_options(argv: Sequence[str], flag: str) -> list[Path]:
    """The paths a rendered argv passes `flag` (`--flag PATH` or `--flag=PATH`), in order."""
    found: list[Path] = []
    for i, token in enumerate(argv):
        name, inline, value = token.partition("=")
        if name != flag:
            continue
        if not inline:
            value = argv[i + 1] if i + 1 < len(argv) else ""
        if not value or value.startswith("--"):
            raise ValueError(f"{argv[1]} requires a path for {flag}")
        found.append(Path(value))
    return found


def _declared_path_options(bundle: Bundle, command: str, spec: CommandSpec, rendered: Sequence[str]) -> list[Path]:
    """The path the rendered `complete` options pass each of its command's `path_options`, or a refusal."""
    found = []
    for option in spec.path_options:
        declared = path_options(["opengwasdb", command, *rendered], f"--{option}")
        required = option in spec.required_path_options
        if len(declared) > 1 or (required and not declared):
            raise ValueError(
                f"{bundle.store_id}: {command} reads the path its `--{option}` names, and the `complete` block "
                f"declares {len(declared) or 'no'} `{option}` path{'s' if declared else ''} in its options; "
                f"it must declare {'exactly' if required else 'at most'} one (#627)"
            )
        found.extend(declared)
    return found


def _resolve(token: str, bundle: Bundle, root: Path) -> list[Path]:
    """Resolve one positional/input token to concrete paths."""
    if token == "analyses":
        # The derived build manifest, not the bundle's audit `analyses.tsv`:
        # `exclude_from_build` rows must never reach the builder (ADR 0025).
        return [paths.build_manifest_path(bundle.store_id, root=root)]
    if token == "store":
        return [paths.store_path(bundle.store_id, root=root)]
    if token == "source":
        return [paths.source_dir(bundle.store_id, root=root)]
    if token == "parent_store":
        # A release that completes its own Store reads its published Store.
        source_id = bundle.store_id if bundle.completes_own_store else bundle.derived_from
        return [paths.store_path(source_id, root=root)]  # type: ignore[arg-type]
    if token in ("besd_prefix", "besd_files"):
        prefix, sets = _besd_source(bundle)
        table = paths.besd_file_sets_path(bundle.store_id, root=root)
        if token == "besd_prefix":
            return [table if prefix is None else prefix]
        if sets is not None:
            return [table, *besd_sources.input_files(sets)]
        return [Path(f"{prefix}{suffix}") for suffix in besd_sources.MEMBERS]
    raise ValueError(f"Unknown path token {token!r}")


#: The option a release declares to size a command's worker pool. `validate`
#: takes the same flag (opengwasdb#315) and is given the count the release
#: declares for its build or completion (stores#358).
#: A completion command's own `--n-workers` is rendered from its options, as
#: every other option is (ADR 0023).
WORKERS_FLAG: str = "n-workers"


def declared_worker_count(bundle: Bundle, *blocks: str) -> int | None:
    """The worker count the release declares, from the first of `blocks` that sets one.

    `blocks` name `build.yaml` blocks (`complete`, then `build`) whose `options`
    may declare `n-workers`. None when none does, so that no flag is rendered and
    the engine's own default is what runs: the planner never invents a count. A
    declared value that is not a positive integer is refused, since it would
    reach a worker pool as it stands.
    """
    for block in blocks:
        section = bundle.build.get(block)
        options = section.get("options") if isinstance(section, Mapping) else None
        if not isinstance(options, Mapping):
            continue
        for key, value in options.items():
            if normalize_option_key(key) != WORKERS_FLAG or value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(
                    f"Bundle {bundle.store_id}: {block}.options {key!r} is {value!r}; a worker "
                    "count is a positive integer"
                )
            return value
    return None


def declared_top_hits(post: dict[str, Any]) -> bool:
    """Whether a build recipe's `post` block declares the Top-Hit Index (`top_hits`, or the `top-hits` alias)."""
    declared = post.get("top_hits") if "top_hits" in post else post.get("top-hits", False)
    if not isinstance(declared, bool):
        raise ValueError(f"post.top_hits is {declared!r}; it is true or false")
    return declared


def declared_ld_stores(post: Mapping[str, Any]) -> tuple[list[str], list[Path]]:
    """The declared LD Store flags and their paths, sorted by ancestry within each mapping.

    An LD Store is an explicit recipe input and never defaulted (#526, #572).
    """
    problems = clump_ld_store_mapping_problems(post)
    if problems:
        raise ValueError(problems[0])
    argv: list[str] = []
    inputs: list[Path] = []
    for key, flag in CLUMP_LD_STORE_FLAGS.items():
        for ancestry, path in sorted(post.get(key, {}).items()):
            argv.extend([flag, f"{ancestry}={path}"])
            inputs.append(Path(path))
    return argv, inputs


def _post_steps(
    store_p: Path,
    post: dict[str, Any],
    spec: CommandSpec,
    n_workers: int | None,
    reference_pins: dict[str, str],
) -> list[Step]:
    """Construct post-build steps, rejecting any the subcommand cannot support.

    Keys the Build Recipe omits fall back to `POST_DEFAULTS`; an explicit value
    overrides the default (issue #128). `n_workers` is the release's declared
    worker count (`declared_worker_count`), given to the `validate` step. A build
    that writes the Top-Hit Index inline meets a declared `top_hits` itself and
    plans no standalone step (stores#357).
    """
    post = {**POST_DEFAULTS, **(post or {})}
    steps: list[Step] = []
    clumps_declared = post.get("clumps")
    if not isinstance(clumps_declared, bool):
        raise ValueError(f"post.clumps is {clumps_declared!r}; it is true or false")
    chromosome_specific_ld = "ld_stores_y" in post or "ld_stores_mt" in post
    track_ld_inputs = bool(reference_pins) or chromosome_specific_ld
    ld_store_argv, ld_store_inputs = (
        declared_ld_stores(post) if clumps_declared or track_ld_inputs else ([], [])
    )
    if clumps_declared and not ld_store_argv:
        raise ValueError(
            "post.clumps is true but the recipe declares no post.ld_stores mapping "
            "(ANCESTRY: LD Store path): the LD Store an ancestry is clumped against is "
            "never defaulted (#526)"
        )
    # Every LD Store a step is given is one of its inputs, so a gated
    # completion binds its content (#627); only CPRA recipes schedule on them,
    # which keeps the dependency graph of pre-CPRA recipes intact.
    ld_store_references = ld_store_inputs if track_ld_inputs else []

    top_hits_declared = declared_top_hits(post)
    if top_hits_declared:
        if spec.top_hits_cmd is None:
            raise ValueError(
                f"top_hits post-processing is not supported or built inline "
                f"for {spec.name} layout"
            )
    if top_hits_declared and not spec.top_hits_inline:
        steps.append(
            Step(
                name="top-hits",
                argv=["opengwasdb", spec.top_hits_cmd, str(store_p)],
                inputs=[store_p],
                outputs=[store_p],
            )
        )

    if post.get("rho"):
        if spec.rho_cmd is None:
            raise ValueError(
                f"rho post-processing is valid only for dense and hybrid layouts, not the ragged layout ({spec.name!r})"
            )
        steps.append(
            Step(
                name="rho",
                argv=["opengwasdb", spec.rho_cmd, str(store_p)],
                inputs=[store_p],
                outputs=[store_p],
            )
        )

    if clumps_declared:
        clump_references = tuple(ld_store_references)
        steps.append(
            Step(
                name="clump",
                argv=[
                    "opengwasdb", CLUMP_COMMAND, str(store_p), *ld_store_argv,
                    *(["--unassigned-ancestry", post["unassigned_ancestry"]] if post.get("unassigned_ancestry") else []),
                ],
                inputs=[store_p, *ld_store_inputs],
                outputs=[store_p],
                reference_inputs=clump_references,
            )
        )

    if post.get("overview"):
        if spec.overview_cmd is None:
            raise ValueError(
                f"overview post-processing is not supported for {spec.name} layout"
            )
        steps.append(
            Step(
                name="overview",
                argv=["opengwasdb", spec.overview_cmd, str(store_p)],
                inputs=[store_p],
                outputs=[store_p],
            )
        )

    if post.get("validate"):
        # `--format json` is the machine-readable verdict `register` records
        # (opengwasdb#175); the text form would leave it searching prose (#195).
        validation_references = (*(Path(path) for path in reference_pins.values()), *ld_store_references)
        steps.append(
            Step(
                name="validate",
                argv=[
                    "opengwasdb",
                    "validate",
                    str(store_p),
                    "--format",
                    "json",
                    *(["--" + WORKERS_FLAG, str(n_workers)] if n_workers is not None else []),
                    *render_options(reference_pins),
                    # `clumps.reclump` runs only given the LD Stores (spec §20.0).
                    *ld_store_argv,
                ],
                inputs=[store_p, *(Path(path) for path in reference_pins.values()), *ld_store_inputs],
                outputs=[],
                reference_inputs=validation_references,
            )
        )

    return steps


def _variant_reference_declaration(
    phase_block: Mapping[str, Any],
    layout: str,
    command: str,
    options: Mapping[str, Any],
    store_id: str,
) -> tuple[Path, dict[str, Any]] | None:
    """Parse an optional `variant_reference` pre-build declaration.

    Returns the declared destination path and its verbatim-rendered extract
    options, or None when the Build Recipe does not declare a pre-stage. The
    declaration is only valid for a Dense-VCF build on a Dense layout or a
    Hybrid build on a Hybrid layout, and its destination must equal the path the
    build step passes as `--variant-reference`; a mismatch is a recipe error
    rather than a second, silently divergent source of truth (#145/#147/#148).
    """
    raw: Any = None
    for block_key in VARIANT_REFERENCE_BLOCK_KEYS:
        if block_key in phase_block:
            raw = phase_block[block_key]
            break
    if raw is None:
        return None

    supported_command = VARIANT_REFERENCE_LAYOUT_COMMANDS.get(str(layout))
    if supported_command != command:
        raise ValueError(
            f"Bundle {store_id}: a variant_reference pre-build stage is declared for "
            f"layout {layout!r} command {command!r}, which does not accept "
            f"--variant-reference. Supported layout/command pairs: "
            f"{sorted(VARIANT_REFERENCE_LAYOUT_COMMANDS.items())}"
        )

    extract_options: dict[str, Any] = {}
    if isinstance(raw, str):
        declared_output = raw
    elif isinstance(raw, Mapping):
        present = [(key, raw[key]) for key in VARIANT_REFERENCE_OUTPUT_KEYS if key in raw]
        if not present:
            raise ValueError(
                f"Bundle {store_id}: variant_reference must name its destination with "
                f"one of {list(VARIANT_REFERENCE_OUTPUT_KEYS)}"
            )
        declared_output = present[0][1]
        if any(value != declared_output for _, value in present[1:]):
            raise ValueError(
                f"Bundle {store_id}: variant_reference declares conflicting destination "
                f"paths: {present}"
            )
        raw_options = raw.get("options")
        if raw_options is not None:
            if not isinstance(raw_options, Mapping):
                raise ValueError(
                    f"Bundle {store_id}: variant_reference 'options' must be a mapping"
                )
            extract_options = dict(raw_options)
            reserved = reserved_options(extract_options, ("column-map",))
            if reserved:
                raise ValueError(
                    f"Bundle {store_id}: variant_reference.options must not set {reserved}; "
                    "the extraction reads through the Build Recipe's checksummed column_map binding"
                )
    else:
        raise ValueError(
            f"Bundle {store_id}: variant_reference must be a path string or a mapping, "
            f"not {type(raw).__name__}"
        )

    if not isinstance(declared_output, str) or not declared_output.strip():
        raise ValueError(
            f"Bundle {store_id}: variant_reference destination must be a non-empty string"
        )

    option_value = options.get("variant-reference")
    if not isinstance(option_value, str) or not option_value.strip():
        raise ValueError(
            f"Bundle {store_id}: variant_reference is declared but build.options does "
            f"not declare a 'variant-reference' path"
        )
    if Path(declared_output) != Path(option_value):
        raise ValueError(
            f"Bundle {store_id}: variant_reference output {declared_output!r} does not "
            f"match build.options 'variant-reference' {option_value!r}"
        )

    return Path(declared_output), extract_options


def indexed_subset_declarations(bundle: Bundle) -> list[IndexedSubsetDeclaration]:
    """Parse and validate optional `indexed_subsets` declarations (pure).

    Absence or an empty list returns `[]`, so a recipe with no declaration
    plans exactly as it did before #209. A Ragged layout has no Dense Component
    and rejects any declaration rather than silently dropping it.
    """
    if INDEXED_SUBSETS_KEY not in bundle.build:
        return []
    raw = bundle.build[INDEXED_SUBSETS_KEY]
    if raw is None:
        raise ValueError(
            f"Bundle {bundle.store_id}: build.yaml {INDEXED_SUBSETS_KEY} must be a "
            "list of declarations, not null; omit the key to declare none"
        )
    if not isinstance(raw, list):
        raise ValueError(
            f"Bundle {bundle.store_id}: build.yaml {INDEXED_SUBSETS_KEY} must be a "
            f"list of declarations, not {type(raw).__name__}"
        )
    if not raw:
        return []

    layout = bundle.layout
    if layout not in INDEXED_SUBSET_LAYOUTS:
        raise ValueError(
            f"Bundle {bundle.store_id}: {INDEXED_SUBSETS_KEY} may be declared only "
            f"for {sorted(INDEXED_SUBSET_LAYOUTS)} layout, not {layout!r}; a Ragged "
            "Store Release has no Dense Component to index"
        )

    declarations: list[IndexedSubsetDeclaration] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw):
        where = f"Bundle {bundle.store_id}: build.yaml {INDEXED_SUBSETS_KEY}[{index}]"
        if not isinstance(entry, Mapping):
            raise ValueError(f"{where} must be a mapping")
        for key in INDEXED_SUBSET_REQUIRED_KEYS:
            value = entry.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{where} requires a non-empty string {key!r}")
        name = str(entry["name"])
        if not is_valid_indexed_subset_name(name):
            raise ValueError(
                f"{where} name {name!r} must match "
                f"{INDEXED_SUBSET_NAME_RE.pattern} and contain no '..'"
            )
        if name in seen:
            raise ValueError(f"{where} duplicates subset name {name!r}")
        seen.add(name)
        checksum = entry.get(INDEXED_SUBSET_CHECKSUM_KEY)
        if checksum is not None and not (
            isinstance(checksum, str) and _SHA256_RE.fullmatch(checksum)
        ):
            raise ValueError(f"{where} checksum must be a 64-character hex sha256")
        options = entry.get(INDEXED_SUBSET_OPTIONS_KEY)
        if options is not None and not isinstance(options, Mapping):
            raise ValueError(f"{where} options must be a mapping")
        if isinstance(options, Mapping):
            reserved = reserved_options(options, INDEXED_SUBSET_RESERVED_OPTION_KEYS)
            if reserved:
                raise ValueError(
                    f"{where} options must not set {reserved}; variant_list and "
                    "reference_assembly are the declaration's own verified inputs"
                )
            unrenderable = unrenderable_options(options)
            if unrenderable:
                raise ValueError(
                    f"{where} options must give a value for {unrenderable} that "
                    "renders as CLI tokens: a string, number or bool, or a "
                    "non-empty list of them"
                )
        declarations.append(
            IndexedSubsetDeclaration(
                name=name,
                resource_id=str(entry["resource_id"]),
                variant_list=Path(str(entry["variant_list"])),
                reference_assembly=str(entry["reference_assembly"]),
                checksum=str(checksum) if checksum is not None else None,
                options=dict(options) if isinstance(options, Mapping) else {},
            )
        )
    return declarations


def _indexed_subset_steps(
    store_p: Path, declarations: list[IndexedSubsetDeclaration]
) -> list[Step]:
    """One `build-indexed-subset` Step per declaration, in declaration order."""
    steps: list[Step] = []
    for declaration in declarations:
        argv = [
            "opengwasdb",
            INDEXED_SUBSET_COMMAND,
            str(store_p),
            declaration.name,
            "--variant-list",
            str(declaration.variant_list),
            "--reference-assembly",
            declaration.reference_assembly,
        ]
        argv.extend(render_options(declaration.options))
        steps.append(
            Step(
                name=indexed_subset_step_name(declaration.name),
                argv=argv,
                inputs=[store_p, declaration.variant_list],
                outputs=[store_p],
            )
        )
    return steps


def _insert_subset_steps(post_steps: list[Step], subset_steps: list[Step]) -> list[Step]:
    """Place declared subset steps after the Store's inline index/rho steps.

    They go before overview and validation, so overview reports them and
    validate audits them (stores #209 acceptance criteria).
    """
    insert_at = next(
        (i for i, s in enumerate(post_steps) if s.name in ("overview", "validate")),
        len(post_steps),
    )
    return [*post_steps[:insert_at], *subset_steps, *post_steps[insert_at:]]


def _select_spec(bundle: Bundle, key: tuple[str, str]) -> tuple[str, CommandSpec]:
    """Resolve the declared subcommand and its spec, or raise NotImplementedError."""
    phase = "complete" if bundle.completion_state == "reference_completed" else "build"
    block = bundle.build.get(phase) or {}
    command = block.get("command", DEFAULT_COMMANDS[key])

    spec = COMMANDS.get(command)
    if spec is None or spec.phase != phase:
        noun = "completion" if phase == "complete" else "build"
        supported = sorted(c for c, s in COMMANDS.items() if s.phase == phase)
        raise NotImplementedError(
            f"Unsupported {bundle.layout} {noun} command {command!r}. "
            f"Configured commands: {supported}"
        )
    return command, spec


def _column_map_arguments(
    bundle: Bundle, spec: CommandSpec, command: str, root: Path
) -> tuple[list[str], list[Path]]:
    """`--column-map` for a build command, from the Build Recipe's checksummed binding.

    The value is a built-in map's name, or the carried map staged under the
    release's work directory (`paths.column_map_path`): a path under the
    artifact root, the same from any checkout. The staged copy is an input of
    the first step, so the workflow stages it, re-hashed against the binding,
    before anything reads it (`ogstores.resources.stage_column_map`). A command
    that takes no map, given a bundle that reads through one, is refused: it
    would read the sources some other way.
    """
    try:
        binding = column_map_binding(bundle.build)
    except ValueError as exc:
        raise ValueError(f"Bundle {bundle.store_id}: {exc}") from exc
    if binding is None or spec.phase != "build":
        return [], []
    if not spec.column_map:
        raise ValueError(
            f"Bundle {bundle.store_id} binds Column Map {binding.name!r}, but {command!r} "
            "reads no source through a Column Map; drop the binding or choose a command that does"
        )
    return _column_map_flag(binding, bundle.store_id, root)


def _column_map_flag(
    binding: ColumnMapBinding, store_id: str, root: Path
) -> tuple[list[str], list[Path]]:
    if binding.file is None:
        return ["--column-map", binding.name], []
    staged = paths.column_map_path(store_id, binding.file, root=root)
    return ["--column-map", str(staged)], [staged]


def plan(
    bundle: Bundle,
    artifact_root: Path | str | None = None,
) -> list[Step]:
    """Generate the sequence of Steps needed to build a Store Release.

    A pure function: reads bundle metadata and returns a list of Step objects
    holding exact opengwasdb argv and explicit inputs/outputs. `artifact_root`
    is the deployment-resolved root from `paths.artifact_root()`; the Build
    Recipe is not consulted for it (issue #126). Performs no I/O beyond path
    construction.

    A release that completes its own Store (`Bundle.completes_own_store`)
    returns its build phase, then its completion phase (ADR 0037); each
    Step's `phase` says which.

    A Dense build writes the Top-Hit Index inline (opengwasdb#312), so a declared
    `top_hits` plans no standalone step after it (stores#357); an index is added
    to an existing Dense Store by running `opengwasdb build-dense-top-hits
    --n-workers N <store>` by hand, as before, because the release workflow
    refuses any re-run over a published release.
    """
    if bundle.completes_own_store:
        return _plan_completing_own_store(bundle, artifact_root)
    if not bundle.layout or not bundle.completion_state:
        raise ValueError(
            f"Bundle {bundle.store_id} missing layout or completion_state in build.yaml"
        )
    key = (bundle.layout, bundle.completion_state)
    if key not in DEFAULT_COMMANDS:
        raise NotImplementedError(
            f"Unsupported layout and completion_state: {key!r}. "
            f"Configured dispatch entries: {sorted(DEFAULT_COMMANDS)}"
        )

    paths.require_valid_store_id(bundle.store_id)
    command, spec = _select_spec(bundle, key)

    if spec.phase == "complete":
        # A two-id child: a completion without `derived_from` completes its
        # own Store and was planned above.
        paths.require_valid_store_id(bundle.derived_from)  # type: ignore[arg-type]

    root = _resolve_artifact_root(artifact_root)
    phase_block = bundle.build.get(spec.phase) or {}
    options = phase_block.get("options") or {}
    reference_pins = declared_reference_pins(bundle, spec.phase)
    reference_inputs = tuple(Path(path) for path in reference_pins.values())
    if command in RAGGED_BUILD_COMMANDS:
        # The declaration is the only source of the value: an option that
        # rendered the same flag would either duplicate it (the CLI takes the
        # last) or contradict the release, and ADR 0040 makes `release.yaml`
        # the one declaration.
        overridden = reserved_options(options, (ASSOCIATION_COVERAGE_FLAG,))
        if overridden:
            raise ValueError(
                f"Bundle {bundle.store_id}: build.options must not set {overridden}; "
                f"--{ASSOCIATION_COVERAGE_FLAG} is the release's declared "
                "association_coverage in release.yaml (ADR 0040)"
            )
    if spec.phase == "build":
        overridden = reserved_options(options, (ADMISSION_RECORD_FLAG,))
        if overridden:
            raise ValueError(
                f"Bundle {bundle.store_id}: build.options must not set {overridden}; "
                f"--{ADMISSION_RECORD_FLAG} is the artifact path "
                f"{paths.admission_record_path(bundle.store_id, root=root)}, which the "
                "registry composes for every build (#428)"
            )
    store_p = paths.store_path(bundle.store_id, root=root)

    regions_args, regions_inputs = _recorded_regions(bundle, spec, command, options, root)
    argv = ["opengwasdb", command]
    for token in spec.positionals:
        argv.extend(str(p) for p in _resolve(token, bundle, root))
    if spec.identity:
        argv.extend(["--store-id", bundle.store_id])
    argv.extend(["--release-id", release_identity.release_id(bundle, completed=False)])
    _refuse_release_id_option(bundle, options, spec.phase)
    if spec.analyses_flag:
        argv.extend(["--analyses", str(paths.build_manifest_path(bundle.store_id, root=root))])
    if command in RAGGED_BUILD_COMMANDS:
        argv.extend(["--" + ASSOCIATION_COVERAGE_FLAG, bundle.association_coverage])
    if spec.phase == "build":
        argv.extend(
            ["--" + ADMISSION_RECORD_FLAG, str(paths.admission_record_path(bundle.store_id, root=root))]
        )
    argv.extend(regions_args)
    if command == besd_sources.BESD_COMMAND and _besd_source(bundle)[1] is not None:
        argv.append("--" + besd_sources.FILE_SETS_FLAG)
    rendered = render_options(options)
    argv.extend(rendered)
    column_map_args, column_map_inputs = _column_map_arguments(bundle, spec, command, root)
    argv.extend(column_map_args)
    not_imputed_args, not_imputed_inputs = _carried_not_imputed(bundle, spec, command, options, root)
    argv.extend(not_imputed_args)

    inputs: list[Path] = []
    for token in spec.inputs:
        inputs.extend(_resolve(token, bundle, root))
    # A two-id child's completion reads its LD panel and exclusions as one completing its own Store does (#627).
    inputs.extend(_declared_path_options(bundle, command, spec, rendered))
    inputs.extend(not_imputed_inputs)
    inputs.extend(column_map_inputs)
    inputs.extend(regions_inputs)
    inputs.extend(reference_inputs)

    steps: list[Step] = []
    declaration = _variant_reference_declaration(
        phase_block, bundle.layout or "", command, options, bundle.store_id
    )
    if declaration is not None:
        ref_output, ref_options = declaration
        manifest_p = paths.build_manifest_path(bundle.store_id, root=root)
        ref_argv = [
            "opengwasdb",
            "extract-variant-reference",
            str(manifest_p),
            "--output-path",
            str(ref_output),
        ]
        # A CPRA build names its Byte Genome and dbSNP table, and extraction against
        # them records the table, which the build checks (opengwasdb 79959537). The
        # pre-stage takes the build's values, so the two cannot diverge; a declaration
        # that names either flag differently is a recipe error.
        for flag, value in reference_pins.items():
            for key in reserved_options(ref_options, (flag,)):
                if ref_options[key] != value:
                    raise ValueError(
                        f"Bundle {bundle.store_id}: variant_reference.options sets --{flag} "
                        f"to {ref_options[key]!r}, but the build's is {value!r}; the "
                        "extraction takes the build's"
                    )
                del ref_options[key]
        ref_argv.extend(render_options(ref_options))
        # The pre-stage reads the same source files, so it reads them through
        # the same map (opengwasdb ADR 0063).
        ref_argv.extend(column_map_args)
        for flag, value in reference_pins.items():
            ref_argv.extend([f"--{flag}", value])
        steps.append(
            Step(
                name="variant-reference",
                argv=ref_argv,
                inputs=[manifest_p, *column_map_inputs, *reference_inputs],
                outputs=[ref_output],
            )
        )
        # The build step consumes the artifact the pre-stage produces, so the
        # planned Step graph shows the dependency (acceptance criterion #147).
        inputs.append(ref_output)

    steps.append(
        Step(
            name=spec.phase, argv=argv, inputs=inputs, outputs=[store_p],
            reference_inputs=reference_inputs,
        )
    )
    # Parse declarations before post-step validation so a Ragged recipe's
    # declaration is refused for the reason that matters (#209).
    subset_declarations = indexed_subset_declarations(bundle)
    n_workers = declared_worker_count(bundle, spec.phase, "build")
    post_steps = _post_steps(store_p, bundle.build.get("post") or {}, spec, n_workers, reference_pins)
    subset_steps = _indexed_subset_steps(store_p, subset_declarations)
    steps.extend(_insert_subset_steps(post_steps, subset_steps))
    return steps


def _plan_completing_own_store(bundle: Bundle, artifact_root: Path | str | None) -> list[Step]:
    """Both phases of a release that completes its own Store under its id (ADR 0037).

    The build phase is exactly what the same bundle plans as `observed_only`
    without its `complete` block, so a Store built and published before the
    bundle gained that block is never rebuilt to complete it (#305). The
    completion phase follows it.
    """
    if bundle.layout not in SINGLE_ID_COMPLETION_LAYOUTS:
        raise ValueError(
            f"Bundle {bundle.store_id}: a reference_completed release with no derived_from "
            f"completes its own Store, which is planned only for "
            f"{sorted(SINGLE_ID_COMPLETION_LAYOUTS)} layout, not {bundle.layout!r}: Dense "
            "completion is the only completion path ported so far. ADR 0037's Observed-View "
            "Check also covers the Dense Component of Hybrid Stores"
        )
    if not isinstance(bundle.build.get("build"), Mapping):
        raise ValueError(
            f"Bundle {bundle.store_id}: a reference_completed release with no derived_from "
            "must declare a 'build' block: its build phase builds and publishes the "
            "Observed-Only Store that its completion phase completes (ADR 0037)"
        )
    # The post steps the completion phase runs on the completed Store are left out of the
    # build phase (ADR 0037: they run in its completion phase). Planned there too, a recipe
    # that gains them after its Observed-Only Store was published would stale that phase,
    # which the release then refuses to re-run over the published Store (#606).
    build_post = {
        key: value
        for key, value in (bundle.build.get("post") or {}).items()
        if key not in COMPLETION_PHASE_POST_KEYS
    }
    observed_only = replace(
        bundle,
        build={
            **{key: value for key, value in bundle.build.items() if key not in ("complete", INDEXED_SUBSETS_KEY)},
            "completion_state": "observed_only",
            "post": build_post,
        },
    )
    build_phase = plan(observed_only, artifact_root=artifact_root)
    return build_phase + _completion_phase(bundle, _resolve_artifact_root(artifact_root))


def _completion_phase(bundle: Bundle, root: Path) -> list[Step]:
    """`complete` from the id's published Store into its staged Store, then the post steps.

    `complete` names the same canonical Store path twice, as its source and
    its destination; `published_store_arg` marks the source, and staging
    rewrites only the destination. The declared post steps then run on the
    staged Store under completion-phase names. Every completion command
    builds the Top-Hit Index inline, so a declared `top_hits` is met by
    `complete` itself and plans no step of its own. The Observed-View Check
    comes last, given the `complete` options its command's `check_options`
    names.
    """
    command, spec = _select_spec(bundle, (bundle.layout, bundle.completion_state))
    block = bundle.build.get("complete") or {}
    options = block.get("options") or {}
    reference_pins = declared_reference_pins(bundle, "complete")
    reference_inputs = tuple(Path(path) for path in reference_pins.values())
    # Refuses any variant_reference pre-stage: no completion command takes one.
    _variant_reference_declaration(block, bundle.layout or "", command, options, bundle.store_id)
    store_p = paths.store_path(bundle.store_id, root=root)

    argv = ["opengwasdb", command]
    published_store_arg: int | None = None
    for token in spec.positionals:
        if token == "parent_store":
            published_store_arg = len(argv)
        argv.extend(str(p) for p in _resolve(token, bundle, root))
    argv.extend(["--release-id", release_identity.release_id(bundle, completed=True)])
    _refuse_release_id_option(bundle, options, "complete")
    rendered = render_options(options)
    argv.extend(rendered)
    not_imputed_args, not_imputed_inputs = _carried_not_imputed(bundle, spec, command, options, root)
    argv.extend(not_imputed_args)
    inputs = [p for token in spec.inputs for p in _resolve(token, bundle, root)]
    inputs.extend(_declared_path_options(bundle, command, spec, rendered))
    inputs.extend(not_imputed_inputs)
    inputs.extend(reference_inputs)
    complete = Step(
        name=spec.phase,
        argv=argv,
        inputs=inputs,
        outputs=[store_p],
        phase=COMPLETION_PHASE,
        published_store_arg=published_store_arg,
        reference_inputs=reference_inputs,
    )

    check_options = _observed_view_check_options(bundle, command, spec, options)
    post = {
        key: value
        for key, value in (bundle.build.get("post") or {}).items()
        if key not in ("top_hits", "top-hits")
    }
    post_steps = _insert_subset_steps(
        _post_steps(
            store_p, post, spec, declared_worker_count(bundle, "complete", "build"), reference_pins
        ),
        _indexed_subset_steps(store_p, indexed_subset_declarations(bundle)),
    )
    check = Step(
        name=OBSERVED_VIEW_CHECK_STEP,
        argv=[
            "opengwasdb",
            OBSERVED_VIEW_CHECK_COMMAND,
            str(store_p),
            str(store_p),
            "--seed",
            str(OBSERVED_VIEW_CHECK_SEED),
            "--n-random",
            str(OBSERVED_VIEW_CHECK_N_RANDOM),
            *check_options,
            "--output",
            str(paths.work_dir(bundle.store_id, root=root) / OBSERVED_VIEW_VERDICT_FILENAME),
        ],
        inputs=[store_p],
        outputs=[],
        phase=COMPLETION_PHASE,
        published_store_arg=2,
    )
    return [
        complete,
        *(
            replace(step, name=completion_step_name(step.name), phase=COMPLETION_PHASE)
            for step in post_steps
        ),
        check,
    ]


def _recorded_regions(
    bundle: Bundle, spec: CommandSpec, command: str, options: Mapping[Any, Any], root: Path
) -> tuple[list[str], list[Path]]:
    """`--regions TABLE` and the table among the inputs, for a command that takes it (#459).

    The table is the bundle's own `sidecars/sparse_regions.tsv`; `load()` noted
    whether it carries one, so this decides without touching the filesystem, and
    the path named is the copy the workflow stages under the release's `work/`
    directory -- `paths.regions_table_path`, the same from any checkout -- whose
    contents are the bundle's bytes (`resources.stage_regions_table`). Staging is
    what the workflow already does for the derived build manifest and for a
    carried Column Map, and it is what makes a changed table rerun the step: the
    staged copy is an input of the step, so the table's content reaches
    Snakemake, and the entry point restages a copy whose bytes have drifted
    (`release.stale_regions_outputs`).

    A plan with no build step reads the Store's `regions.tsv` and is given no
    flag, so a two-id child is exempt however its bundle is written. A build
    command that takes no such flag, given a bundle that carries a table, is
    refused: it would build a Store with no regions to record. A bundle that
    carries no table plans exactly as it did before #459 -- the eQTLGen cis-only
    Stores record none. A recipe option rendering the same flag is refused rather
    than allowed to contradict or duplicate the table, and a bundle whose entry at
    that path is not a carried file is refused rather than built without the
    regions it meant to record.
    """
    if spec.phase != "build":
        return [], []
    if bundle.sparse_regions_defect:
        raise ValueError(
            f"Bundle {bundle.store_id}: {bundle.sparse_regions_defect}; the bundle's recorded "
            f"regions ({SPARSE_REGIONS_SIDECAR}) are what {spec.phase}.options is given as "
            f"--{REGIONS_FLAG} (opengwas/opengwasdb#430)"
        )
    overridden = reserved_options(options, (REGIONS_FLAG,))
    if overridden:
        raise ValueError(
            f"Bundle {bundle.store_id}: {spec.phase}.options must not set {overridden}; "
            f"--{REGIONS_FLAG} is the bundle's recorded regions table "
            f"({SPARSE_REGIONS_SIDECAR}, opengwas/opengwasdb#430), which the "
            "registry composes whenever the bundle carries one"
        )
    if bundle.sparse_regions_path is None:
        return [], []
    if not spec.regions_table:
        raise ValueError(
            f"Bundle {bundle.store_id} carries {SPARSE_REGIONS_SIDECAR}, but {command!r} takes no "
            f"--{REGIONS_FLAG}: the Store it builds would record no regions. Drop the table, or "
            "choose a build command that keeps it (opengwas/opengwasdb#430)"
        )
    table = paths.regions_table_path(bundle.store_id, root=root)
    return [f"--{REGIONS_FLAG}", str(table)], [table]


def _carried_not_imputed(
    bundle: Bundle, spec: CommandSpec, command: str, options: Mapping[Any, Any], root: Path
) -> tuple[list[str], list[Path]]:
    """`--not-imputed TABLE` and the table among the inputs, for a completion of a bundle that carries one (#618).

    The table is the bundle's own `sidecars/not_imputed.json`, bound by checksum
    in build.yaml; `load()` noted whether it is carried, so this decides without
    reading it. The path named is the copy the workflow stages under the release's
    `work/` directory (`paths.not_imputed_path`, `resources.stage_not_imputed`),
    which is an input of the step: a gated completion's evidence binds its
    content, and the workflow stages it afresh from the bound bytes just before
    the step runs (`resources.stage_not_imputed_for_step`). A build phase is given nothing, so
    the Observed-Only build plans as it did without the table.

    Refused, by name: a table and binding that disagree (one without the other,
    or an entry that is not a carried file), a completion command that takes no
    such flag, and a recipe option rendering the same flag, which would name a
    second list. A bundle that carries neither plans as before #618.
    """
    if spec.phase != "complete":
        return [], []
    disagreement = not_imputed_agreement(bundle)
    if disagreement:
        raise ValueError(
            f"Bundle {bundle.store_id}: {disagreement}; the bound {NOT_IMPUTED_SIDECAR} is the "
            f"Analyses its completion leaves Observed-Only (#618)"
        )
    if bundle.not_imputed_path is None:
        return [], []
    if NOT_IMPUTED_FLAG not in spec.path_options:
        raise ValueError(
            f"Bundle {bundle.store_id} carries {NOT_IMPUTED_SIDECAR}, but {command!r} takes no "
            f"--{NOT_IMPUTED_FLAG}: it would fill the Analyses the table leaves Observed-Only (#618)"
        )
    overridden = reserved_options(options, (NOT_IMPUTED_FLAG,))
    if overridden:
        raise ValueError(
            f"Bundle {bundle.store_id}: complete.options must not set {overridden}; "
            f"--{NOT_IMPUTED_FLAG} is the bundle's carried {NOT_IMPUTED_SIDECAR}, which the registry "
            "composes whenever the bundle carries one (#618)"
        )
    staged = paths.not_imputed_path(bundle.store_id, root=root)
    return [f"--{NOT_IMPUTED_FLAG}", str(staged)], [staged]


def needs_besd_file_sets(bundle: Bundle) -> bool:
    """Whether `plan()` gives this release's build a table of BESD file sets (#742), read off the plan."""
    return any(
        step.phase == BUILD_PHASE and f"--{besd_sources.FILE_SETS_FLAG}" in step.argv for step in plan(bundle)
    )


def needs_recorded_regions(bundle: Bundle) -> bool:
    """Whether `plan()` gives this release's build the regions table the bundle records (#459).

    Read off the plan itself, so the planner and the run-time guard that refuses
    a runtime without `build-ragged-ssf --regions`
    (`resources.verify_regions_for_releases`) cannot disagree about which releases
    need one: a release that plans no build step -- a two-id child completing its
    parent -- needs no flag, however its bundle is written, and one that completes
    its own Store needs it on the build phase the planner gives it (ADR 0037).
    """
    return any(
        step.phase == BUILD_PHASE and f"--{REGIONS_FLAG}" in step.argv for step in plan(bundle)
    )


def _observed_view_check_options(
    bundle: Bundle, command: str, spec: CommandSpec, options: Mapping[Any, Any]
) -> list[str]:
    """The `check_options` of `command`, rendered from its `complete` options as `complete` renders them.

    Each must be declared with a value (see `COMMANDS`), so the check that
    gates the swap is never planned without one.
    """
    declared = {normalize_option_key(key): key for key in options}
    missing = [name for name in spec.check_options if options.get(declared.get(name)) in (None, "")]
    if missing:
        raise ValueError(
            f"Bundle {bundle.store_id}: {command} completes its own Store, so its 'complete' block "
            f"must declare {', '.join(repr(name) for name in spec.check_options)}, which the "
            f"Observed-View Check that gates the replacement is given too; it declares no "
            f"{', '.join(repr(name) for name in missing)} option (ADR 0037)"
        )
    return render_options({declared[name]: options[declared[name]] for name in spec.check_options})


__all__ = [
    "ADMISSION_RECORD_FLAG",
    "ASSOCIATION_COVERAGE_FLAG",
    "BUILD_PHASE",
    "COMMANDS",
    "COMPLETED_RELEASE_SUFFIX",
    "COMPLETION_PHASE",
    "COMPLETION_STEP_PREFIX",
    "DEFAULT_COMMANDS",
    "INDEXED_SUBSET_COMMAND",
    "OBSERVED_VIEW_CHECK_COMMAND",
    "OBSERVED_VIEW_CHECK_N_RANDOM",
    "OBSERVED_VIEW_CHECK_SEED",
    "OBSERVED_VIEW_CHECK_STEP",
    "OBSERVED_VIEW_VERDICT_FILENAME",
    "POST_DEFAULTS",
    "RAGGED_BUILD_COMMANDS",
    "RAGGED_SSF_COMMAND",
    "REGIONS_FLAG",
    "NOT_IMPUTED_FLAG",
    "REGISTER_STEPS",
    "SINGLE_ID_COMPLETION_LAYOUTS",
    "VARIANT_REFERENCE_BLOCK_KEYS",
    "VARIANT_REFERENCE_COMMANDS",
    "VARIANT_REFERENCE_LAYOUT_COMMANDS",
    "VARIANT_REFERENCE_OUTPUT_KEYS",
    "WORKERS_FLAG",
    "CommandSpec",
    "IndexedSubsetDeclaration",
    "Step",
    "completion_step_name",
    "declared_ld_stores",
    "declared_worker_count",
    "indexed_subset_declarations",
    "needs_besd_file_sets",
    "needs_recorded_regions",
    "plan",
    "planned_before_admission_record",
    "release_register",
    "render_options",
]
