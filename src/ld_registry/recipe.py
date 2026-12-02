"""The HGDP+1kGP LD Store and Genotype Store recipe (#541; docs/spec/ld-store-registry.md, "The recipe").

From a panel's converted inputs (one pgen fileset per chromosome, its keep
file and its PC File), it builds an LD Store, or with `--genotypes` a Genotype
Store, through the engine's command line alone (ADR 0023):

1. a Genotype Store's inputs are staged first, as `build92.sh` (ogld#92) did:
   read-only copies, modification times kept, in `pgen/` and `inputs/` beside
   the sidecar, because a sidecar pins its pgens by a path relative to itself,
   each checked against the published LD Store's provenance (`source.sha256`,
   and `adjustment.pc_file.sha256` for the PC File);
2. `opengwasdb ld build`, with the flags today's Stores were built with, and
   Partner Rows at `--t-partner` 0.01, which the engine now requires;
3. `opengwasdb ld validate`;
4. the record writer, recording these commands as the Store's `rebuild`.

Each engine command runs in build92.sh's environment: one BLAS thread, no
user site, and a `TMPDIR` beside the Store that a successful build removes.

The plink2 conversion that makes the inputs stays in opengwasdb
(`scripts/ld/build_hgdp1kgp.py convert`, build-inputs §3).
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from ld_registry import REPO_ROOT, byte_genome, record
from ld_registry.record import lookup
from ld_registry.conversion import ConversionRefusal, effective_keep_provenance, sha256_of
from ld_registry.argv import options as argv_options
from ld_registry.argv import values as argv_values
from ld_registry.ids import require_valid_ld_id
from ld_registry.provenance import ld_info, pc_file_sha256, pinned_sha256
from ld_registry.writer import Written, write_record
from ogstores.store_info import Runner, run_engine
from ogstores.store_size import store_size_on_disk

REPOSITORY = "opengwas/opengwasdb-stores"

PANELS: tuple[str, ...] = ("AFR", "AMR", "EAS", "EUR", "SAS")
CHROMS: tuple[int, ...] = tuple(map(int, record.AUTOSOMES))

#: The flags the HGDP+1kGP Stores were built with: the ten Stores' provenance
#: (k 10 of target 10, k_min 5, mac_min 20, info_min null, r_scale 511) and
#: build92.sh's command line. `--t-partner` is the owner's 0.01 for these panels
#: (opengwasdb ADR 0097); the engine has no default for it or for `--r-scale`.
#: The Genotype Stores were built with it; the LD Stores OGL-00001 to 00005
#: were not (no Partner Rows), so an LD Store this recipe builds differs from them.
K = 10
K_MIN = 5
R_SCALE = 511
T_PARTNER = 0.01
MAC_MIN = 20
INFO_MIN = "none"
#: The threads each kind was built at, as its provenance's `build.threads` records.
THREADS = {"ld_store": 16, "genotype_store": 8}
#: build92.sh's environment for the engine: one BLAS thread, and no user site
#: packages (a user-site numpy shadows the environment's). `TMPDIR` is added per Store.
ENVIRONMENT: Mapping[str, str] = {
    "OPENBLAS_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "PYTHONNOUSERSITE": "1",
}


@dataclass(frozen=True)
class Inputs:
    """Where a panel's converted inputs are: `<pgen_root>/<PANEL>/chr<N>.{pgen,psam,pvar}`,
    `<keep_root>/<PANEL>.keep` and `<pcs_root>/<PANEL>.eigenvec` (opengwasdb's
    `scripts/ld/test_panel/roots.py` names)."""

    pgen_root: Path
    keep_root: Path
    pcs_root: Path
    chroms: tuple[int, ...] = CHROMS
    #: Where the published LD Stores are, `<root>/hgdp1kgp-v2-<PANEL>-k10.store`: a Genotype
    #: Store's staged copies are checked against its panel's LD Store's `source.sha256`.
    ld_stores_root: Path | None = None
    byte_genome: Path | None = None


def host_inputs() -> Inputs:
    """The inputs on the IEU host, each overridable by opengwasdb's variable for it (the Byte Genome by ours)."""
    def root(variable: str, default: str) -> Path:
        return Path(os.environ.get(variable, default))

    return Inputs(
        pgen_root=root("OPENGWASDB_LD_PGEN_V2", "/data/opengwasdb/work/ogld/phased_v2_pgen"),
        keep_root=root("OPENGWASDB_LD_KEEP", "/data/opengwasdb/work/ogld/keep"),
        pcs_root=root("OPENGWASDB_LD_PCS", "/data/opengwasdb/work/ogld/pcs"),
        ld_stores_root=root("OPENGWASDB_LD_STORES", "/data/opengwasdb/work/ogld/stores"),
        # `opengwasdb ld build` forms every CPRA on a GRCh38 Byte Genome and refuses to run without one
        # (opengwasdb#525, ADR 0108 §7); its sidecar `<file>.json` is beside it.
        byte_genome=root("OPENGWASDB_LD_BYTE_GENOME", "/data/opengwasdb/reference/grch38/GRCh38.primary.bytes"),
    )


def panel_id(panel: str, store: str | None = None) -> str:
    base = f"hgdp1kgp-v2-{panel}"
    return f"{base}-{store}" if store else base


def store_name(panel: str) -> str:
    return f"{panel_id(panel)}-k{K}.store"


@dataclass(frozen=True)
class Plan:
    """One build: the Store it writes, the inputs it stages, and its two engine commands."""

    kind: str
    store: Path
    copies: tuple[tuple[Path, Path], ...]
    build: tuple[str, ...]
    validate: tuple[str, ...]
    #: The LD Store whose `source.sha256` the staged copies must match; a Genotype Store's alone.
    checksums_from: Path | None = None
    #: The chromosomes the Store holds, as `record.CHROMOSOMES` names them.
    chromosomes: tuple[str, ...] = record.AUTOSOMES
    #: The staged psam that must carry every kept sample's sex: a Store holding X's alone.
    sex_psam: Path | None = None
    #: Each Y or MT fileset's (source keep, source conversion record), which must agree (`require_conversion_matches`).
    conversions: tuple[tuple[Path, Path], ...] = ()
    #: Whether the panel's published autosome-only LD Store pins the staged copies (`checksums_from`). Y and MT have
    #: none, so only a conversion's keep is checked, against its record.
    pinned_by_ld_store: bool = True
    #: Staged files that LD Store does not pin: the main Store's X, which it never held.
    unpinned: tuple[str, ...] = ()
    #: The panel's main Store, whose passed PC Check a Y or MT Store borrows (`--pc-check-from`); it must be built first.
    lender: Path | None = None

    @property
    def commands(self) -> tuple[tuple[str, ...], ...]:
        return (self.build, self.validate)

    @property
    def script(self) -> str:
        """The record's `rebuild.script`: the engine subcommand the build runs."""
        return "opengwasdb ld build --genotypes" if self.kind == "genotype_store" else "opengwasdb ld build"


def validate_command(store: Path | str, threads: int | str | None = None) -> tuple[str, ...]:
    """`opengwasdb ld validate [--threads N] <store>`: the validation every recipe and rebuild runs."""
    return ("opengwasdb", "ld", "validate", *(("--threads", str(threads)) if threads is not None else ()), str(store))


def plan_build(kind: str, panel: str, out: Path, inputs: Inputs, threads: int | None = None) -> Plan:
    """The build of `panel`'s Store of `kind` into the directory `out`, as `out/<panel id>-k10.store`."""
    if kind not in record.KINDS:
        raise ValueError(f"{kind!r} is not one of {', '.join(record.KINDS)}")
    threads = THREADS[kind] if threads is None else threads
    out = Path(out)
    store = out / store_name(panel)
    pgens = [inputs.pgen_root / panel / f"chr{chrom}.pgen" for chrom in inputs.chroms]
    chromosomes = tuple(map(str, inputs.chroms))
    keep = inputs.keep_root / f"{panel}.keep"
    pcs = inputs.pcs_root / f"{panel}.eigenvec"
    copies: list[tuple[Path, Path]] = []
    if kind == "genotype_store":
        for pgen in pgens:
            copies += [(pgen.with_suffix(f".{ext}"), out / "pgen" / pgen.with_suffix(f".{ext}").name)
                       for ext in ("pgen", "psam", "pvar")]
        copies += [(keep, out / "inputs" / keep.name), (pcs, out / "inputs" / pcs.name)]
        staged = {source: target for source, target in copies}
        pgens, keep, pcs = [staged[p] for p in pgens], staged[keep], staged[pcs]

    build = ["opengwasdb", "ld", "build", str(store)]
    if kind == "genotype_store":
        build.append("--genotypes")
    if inputs.byte_genome is not None:
        build += [byte_genome.FLAG, str(inputs.byte_genome)]
    for pgen in pgens:
        build += ["--pgen", str(pgen)]
    build += [
        "--keep", str(keep),
        "--pcs", str(pcs),
        # The PC Files were made by ogld's make_pcs.py, and every Store's provenance says so.
        "--pc-source", f"ogld scripts/make_pcs.py on HGDP+1kGP v2 {panel} (ADR 0002)",
        "--panel-id", panel_id(panel),
        "--ancestry", panel,
        "--genotype-source", f"HGDP+1kGP phased v2 (Koenig et al. 2024), {panel}, converted by build-inputs §3",
        "--k", str(K),
        "--k-min", str(K_MIN),
        "--r-scale", str(R_SCALE),
        "--t-partner", str(T_PARTNER),
        "--mac-min", str(MAC_MIN),
        "--info-min", INFO_MIN,
        "--threads", str(threads),
    ]  # fmt: skip
    validate = validate_command(store, threads)
    checksums_from = None
    if kind == "genotype_store" and inputs.ld_stores_root is not None:
        checksums_from = inputs.ld_stores_root / store_name(panel)
    return Plan(kind, store, tuple(copies), tuple(build), validate, checksums_from, chromosomes)


@dataclass(frozen=True)
class StoreSpec:
    """One of a panel's three Stores: what it holds, and what follows from that (ADR 0109 decision 5)."""

    name: str
    chromosomes: tuple[str, ...]
    #: A Y or MT Store: built over its conversion's effective keep, with the haploid MAC floor.
    haploid: bool


#: The panel's three Stores (opengwasdb#519; a Store has one sample axis). Main holds the autosomes and X over the
#: unrelated keep; Y and MT each hold one chromosome over its own effective keep.
#: **Order matters:** a Y or MT Store is planned after its panel's main Store and depends on it: by the owner's ruling
#: (#519) it is PC-adjusted (k = 10) and borrows the main Store's PC Check (`--pc-check-from`, engine v0.30.0), which
#: needs that Store built, at `<out>/main/`, first (`require_lender`).
SPECS: tuple[StoreSpec, ...] = (
    StoreSpec("main", (*record.AUTOSOMES, "X"), haploid=False),  # the autosomes are `Inputs.chroms`
    StoreSpec("Y", ("Y",), haploid=True),
    StoreSpec("MT", ("MT",), haploid=True),
)
MAIN = SPECS[0].name
STORES: tuple[str, ...] = tuple(spec.name for spec in SPECS)
HAPLOID_STORES: tuple[str, ...] = tuple(spec.name for spec in SPECS if spec.haploid)


def plan_panel(panel: str, out: Path, inputs: Inputs, threads: int | None = None) -> tuple[Plan, Plan, Plan]:
    """`panel`'s three Genotype Stores, main then Y then MT, each staged and built in `out/<store>/`.

    Plans only: it reads nothing. Y and MT depend on main (`SPECS`), so main is first. All three take the same
    flags, so the same `r_scale` (clumping refuses a Y or MT Store whose `r_scale` differs from the ancestry's
    main Store's); Y and MT take the engine's own floor on a variant's MAC (`--mac-min-haploid`, ADR 0109), which
    this does not restate. Main's `--keep` is the panel's unrelated keep, and X's psam is
    to carry the sex of each kept sample (`sex_psam`); its autosomes stay pinned to the panel's published LD Store.
    Y's and MT's keep is their effective keep, and each stages its conversion record beside its pgen,
    where the engine reads it, as main stages X's drop record (`chrX.x-male-het.json`) beside chrX.
    """
    threads = THREADS["genotype_store"] if threads is None else threads
    plans: list[Plan] = []
    lender = Path(out) / MAIN / f"{panel_id(panel)}-{MAIN}-k{K}.store"
    for spec in SPECS:
        store = spec.name
        base = Path(out) / store
        name = f"{panel_id(panel)}-{store}-k{K}.store"
        pgen_dir, inputs_dir = base / "pgen", base / "inputs"
        chromosomes = spec.chromosomes if spec.haploid else (*map(str, inputs.chroms), "X")
        copies: list[tuple[Path, Path]] = []
        for chrom in chromosomes:
            for ext in ("pgen", "psam", "pvar"):
                copies.append((inputs.pgen_root / panel / f"chr{chrom}.{ext}", pgen_dir / f"chr{chrom}.{ext}"))
        conversions: list[tuple[Path, Path]] = []
        if not spec.haploid:
            # X's drop record, which the build refuses an X fileset without (opengwasdb#526).
            drops = inputs.pgen_root / panel / "chrX.x-male-het.json"
            copies.append((drops, pgen_dir / drops.name))
        if spec.haploid:
            keep_source = inputs.pgen_root / panel / f"chr{store}.keep"
            conversion = inputs.pgen_root / panel / f"chr{store}.conversion.json"
            copies.append((conversion, pgen_dir / conversion.name))
            conversions.append((keep_source, conversion))
        else:
            keep_source = inputs.keep_root / f"{panel}.keep"
        pcs_source = inputs.pcs_root / f"{panel}.eigenvec"
        copies += [(keep_source, inputs_dir / keep_source.name), (pcs_source, inputs_dir / pcs_source.name)]
        build = [
            "opengwasdb", "ld", "build", str(base / name), "--genotypes",
            *((byte_genome.FLAG, str(inputs.byte_genome)) if inputs.byte_genome is not None else ()),
            *[arg for chrom in chromosomes for arg in ("--pgen", str(pgen_dir / f"chr{chrom}.pgen"))],
            "--keep", str(inputs_dir / keep_source.name),
            "--pcs", str(inputs_dir / pcs_source.name),
            *(("--pc-check-from", str(lender)) if spec.haploid else ()),
            "--pc-source", f"ogld scripts/make_pcs.py on HGDP+1kGP v2 {panel} (ADR 0002)",
            "--panel-id", panel_id(panel, store),
            "--ancestry", panel,
            "--genotype-source", f"HGDP+1kGP phased v2 (Koenig et al. 2024) and gnomAD v3.1.2, {panel}, "
                                 f"chromosomes {' '.join(chromosomes)}, converted by build-inputs §3 and ADR 0109",
            "--k", str(K), "--k-min", str(K_MIN), "--r-scale", str(R_SCALE), "--t-partner", str(T_PARTNER),
            "--mac-min", str(MAC_MIN),
            "--info-min", INFO_MIN, "--threads", str(threads),
        ]  # fmt: skip
        plans.append(Plan(
            "genotype_store", base / name, tuple(copies), tuple(build), validate_command(base / name, threads),
            checksums_from=None if spec.haploid or inputs.ld_stores_root is None else inputs.ld_stores_root / store_name(panel),
            chromosomes=chromosomes,
            sex_psam=None if spec.haploid else pgen_dir / "chrX.psam",
            conversions=tuple(conversions), pinned_by_ld_store=not spec.haploid,
            unpinned=() if spec.haploid else tuple(f"chrX.{ext}" for ext in ("pgen", "psam", "pvar", "x-male-het.json")),
            lender=lender if spec.haploid else None,
        ))
    main, y, mt = plans
    return main, y, mt


def require_lender(plan: Plan, runner: Runner | None = None) -> None:
    """Refuse a Y or MT Store whose main Store is not built, or is not a passed main Store of the same panel.

    The main Store's provenance is read through `opengwasdb ld info`, never by opening its files.
    It must be this panel's main Store (panel id and ancestry), have run a PC Check, and not have borrowed
    one; whether that check passed, and is the one this build would have judged (PC File, k, k_min), is the
    engine's to refuse by field (ADR 0109, D5). A plan without a lender is not asked.
    """
    if plan.lender is None:
        return
    if not plan.lender.exists():
        raise RecipeRefusal(f"{plan.lender}: the main Store is not built yet; a Y or MT Store borrows its PC Check")
    info = ld_info(plan.lender, runner=runner)
    ancestry = argv_values(plan.build, "--ancestry")[0]
    expected = f"{argv_values(plan.build, '--panel-id')[0].rsplit('-', 1)[0]}-{MAIN}"
    found = (lookup(info, "panel.id")[1], lookup(info, "panel.ancestry")[1])
    if found[0] != expected:
        raise RecipeRefusal(f"{plan.lender}: its panel is {found[0]!r}, not the main Store {expected!r} of this panel")
    if found[1] != ancestry:
        raise RecipeRefusal(f"{plan.lender}: its ancestry is {found[1]!r}, not {ancestry!r}")
    if lookup(info, "adjustment.pc_check_from")[0]:
        raise RecipeRefusal(f"{plan.lender}: its PC Check is itself borrowed; borrow it from the Store that ran it")
    if not isinstance(lookup(info, "adjustment.pc_check")[1], dict):
        raise RecipeRefusal(f"{plan.lender}: it ran no PC Check, so it lends none")


def require_conversion_matches(plan: Plan) -> dict[str, str]:
    """Refuse a Y or MT input whose effective keep is not the one its conversion made; return each keep's sha256.

    The check is `ld_registry.conversion.effective_keep_provenance`, the one both this recipe and the LD
    panel's block construction call. It refuses before anything is staged: the engine would refuse
    too (its samples hash), but only after the pgens were copied.
    """
    found: dict[str, str] = {}
    for keep, conversion in plan.conversions:
        digest = sha256_of(keep) if keep.is_file() else None   # taken once; a missing keep is refused below
        try:
            provenance = effective_keep_provenance(conversion, keep, keep_sha256=digest)
        except ConversionRefusal as exc:
            raise RecipeRefusal(str(exc)) from exc
        found[keep.name] = provenance["keep_sha256"]
    return found


def require_x_sex(psam: Path, keep: Path) -> None:
    """Refuse an X psam that does not carry the sex (1 male, 2 female) of each sample in `keep`.

    A build counts a male's one X copy from the psam's `SEX` column, which the conversion's
    `--update-sex` writes; without it, or with a kept sample of unknown sex, the engine refuses X.
    Samples outside the keep are not asked.
    """
    for path in (psam, keep):
        if not path.is_file():
            raise RecipeRefusal(f"{path}: missing")
    kept = {line for line in keep.read_text(encoding="utf-8").splitlines()[1:] if line}
    rows = [line.split("\t") for line in psam.read_text(encoding="utf-8").splitlines() if line]
    if not rows or not rows[0][0].startswith("#"):
        raise RecipeRefusal(f"{psam}: no header")
    header = [column.lstrip("#") for column in rows[0]]
    if "SEX" not in header:
        raise RecipeRefusal(f"{psam}: has no SEX column; X needs every kept sample's sex (convert with --update-sex)")
    sex, iid = header.index("SEX"), header.index("IID") if "IID" in header else 0
    unknown = [row[iid] for row in rows[1:] if row[iid] in kept and (len(row) <= sex or row[sex] not in ("1", "2"))]
    if unknown:
        shown = ", ".join(unknown[:5]) + (f" and {len(unknown) - 5} more" if len(unknown) > 5 else "")
        raise RecipeRefusal(f"{psam}: {len(unknown)} kept sample(s) have no sex (SEX 1 or 2): {shown}")


def rebuild_section(
    commands: Sequence[Sequence[str]],
    version: str,
    environment: str,
    script: str,
    inputs: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """The record's `rebuild` a recipe writes: this repository at `version`, `script`, the engine `commands`
    as run from its root, and the files they read (`inputs`, by name, each its `path`) when given.

    The writer pins each input's sha256 from the Store's own `source.sha256` (#542).
    """
    section: dict[str, Any] = {
        "repository": REPOSITORY,
        "version": version,
        "script": script,
        "commands": [shlex.join(["pixi", "run", "-e", environment, *command]) for command in commands],
    }
    if inputs is not None:
        section["inputs"] = {name: dict(entry) for name, entry in inputs.items()}
    return section


class RecipeRefusal(ValueError):
    """The recipe will not run; the message names what it refuses."""


#: Runs one engine command in an environment added to this one, raising when it fails; tests pass a stub.
CommandRunner = Callable[[Sequence[str], Mapping[str, str]], None]
#: Copies one input, keeping its modification time, and checks it against a sha256 when given one.
Copier = Callable[..., None]


def run_command(argv: Sequence[str], environment: Mapping[str, str] | None = None) -> None:
    """Run `argv` with `environment` added, its output to this terminal, and say how long it took."""
    print(f"$ {shlex.join(argv)}", flush=True)
    started = time.monotonic()
    done = subprocess.run(list(argv), check=False, env={**os.environ, **(environment or {})})
    print(f"  exit {done.returncode} after {time.monotonic() - started:.0f}s", flush=True)
    if done.returncode != 0:
        raise RecipeRefusal(f"`{shlex.join(argv)}` exited {done.returncode}")


def engine_tmpdir(store: Path) -> Path:
    return store.parent / f".{store.name}.tmp"


def run_in_environment(commands: Sequence[Sequence[str]], store: Path, run: CommandRunner) -> None:
    """Run `commands` in build92.sh's environment, `TMPDIR` beside `store`, removed once all succeed."""
    tmpdir = engine_tmpdir(store)
    tmpdir.mkdir(parents=True, exist_ok=True)
    for command in commands:
        run(command, {**ENVIRONMENT, "TMPDIR": str(tmpdir)})
    shutil.rmtree(tmpdir)


#: The engine change that adds `opengwasdb ld import --plan-only` (#542).
PLAN_ONLY_CHANGE = "opengwas/opengwasdb#502 (opengwasdb-stores#542)"
#: The probe: an engine without the option refuses it by its CLI's own error before printing any help.
PLAN_ONLY_PROBE = ("opengwasdb", "ld", "import", "--plan-only", "--help")


def require_plan_only(runner: Runner | None = None) -> None:
    """Refuse an engine without `opengwasdb ld import --plan-only`, from the CLI's own answer.

    The probe `PLAN_ONLY_PROBE` exits 0 when the option exists. An engine without
    it exits non-zero with its "No such option" error naming `--plan-only`, which
    is refused naming `PLAN_ONLY_CHANGE`; any other failure, an engine not on
    PATH included, is refused with its own error. Nothing is tried instead.
    """
    try:
        done = run_engine(PLAN_ONLY_PROBE, runner=runner)
    except OSError as exc:
        raise RecipeRefusal(f"`{shlex.join(PLAN_ONLY_PROBE)}` could not run: {exc}") from exc
    if done.returncode == 0:
        return
    said = f"{done.stderr}\n{done.stdout}"
    if re.search(r"No such option\W*--plan-only\b", said, re.IGNORECASE):
        raise RecipeRefusal(
            f"the engine on PATH has no `opengwasdb ld import --plan-only`, which {PLAN_ONLY_CHANGE} adds; "
            "run against an engine with it, or wait for the lock to move to one"
        )
    raise RecipeRefusal(f"`{shlex.join(PLAN_ONLY_PROBE)}` exited {done.returncode}: {said.strip()}")


class Recording(NamedTuple):
    """What a record's `rebuild` names besides the commands: the commit, and the pixi environment."""

    version: str
    environment: str


def refuse_before_running(store: Path, inputs: Iterable[Path], *, staged: Iterable[Path] = ()) -> None:
    """Every recipe's prelude: a Store that exists, a staged input that exists, and a missing input are refused."""
    if store.exists():
        raise RecipeRefusal(f"{store} exists; a Store is never replaced")
    present = [str(target) for target in staged if target.exists()]
    if present:
        raise RecipeRefusal(f"{', '.join(present)} exist; a build stages its own inputs")
    missing = [str(path) for path in inputs if not path.exists()]
    if missing:
        raise RecipeRefusal(f"missing inputs: {', '.join(missing)}")


def require_read_only_donor(donor: Path, store: Path, *other_outputs: Path) -> None:
    """Keep an import's output and work paths disjoint from its donor."""
    source = donor.resolve()
    for output in (store, engine_tmpdir(store), *other_outputs):
        target = output.resolve()
        if target.is_relative_to(source) or source.is_relative_to(target):
            raise RecipeRefusal(f"{output} overlaps the read-only --join-onto Store {donor}")


def require_byte_genome(path: Path) -> tuple[Path, Path]:
    try:
        return byte_genome.require_files(path)
    except ValueError as exc:
        raise RecipeRefusal(str(exc)) from exc


def refuse_before_recording(
    store: Path,
    inputs: Iterable[Path],
    *,
    ld_root: Path,
    ld_id: str,
    staged: Iterable[Path] = (),
    version: str | None = None,
    environment: str | None = None,
) -> Recording:
    """The prelude of a recipe that writes `ld_id`'s record, and what that record's `rebuild` names.

    Beyond `refuse_before_running`, it refuses an id that is not `OGL-` and five
    digits and one whose record already holds a Store (the writer would refuse
    either after the run), and a dirty checkout. It returns the version
    (`repository_version`) and environment (`PIXI_ENVIRONMENT_NAME`, default
    `dev`) the record names, either given.
    """
    try:
        require_valid_ld_id(ld_id)
    except ValueError as exc:
        raise RecipeRefusal(str(exc)) from exc
    refuse_before_running(store, inputs, staged=staged)
    path = record.record_path(Path(ld_root), ld_id)
    if path.exists():
        document, _ = record.read_document(path)
        if document and document.get("location"):
            raise RecipeRefusal(f"{path}: {ld_id} already records the Store at {document['location']}")
    return Recording(
        version or repository_version(),
        environment or os.environ.get("PIXI_ENVIRONMENT_NAME", "dev"),
    )


def stage_copy(source: Path, target: Path, sha256: str | None = None) -> None:
    """A read-only copy of `source` with its modification time, as build92.sh's `cp --preserve=timestamps`.

    Given `sha256`, the copy must have it, as build92.sh checked its copies
    against the published LD Store's source checksums; one that does not is
    removed and refused.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    if sha256 is not None and (found := sha256_of(target)) != sha256:
        target.unlink()
        raise RecipeRefusal(f"{target}: sha256 {found}, but the LD Store read {target.name} as {sha256}")
    target.chmod(target.stat().st_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def repository_version(repository: Path = REPO_ROOT) -> str:
    """The commit this checkout is at, as `git describe` names it (every merge to `main` is tagged).

    A checkout with uncommitted changes or untracked files is refused: a
    recorded `rebuild.version` must name a commit the Store can be rebuilt from,
    and an untracked module would run without being in it.
    """
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=repository, capture_output=True, text=True, check=True).stdout

    changed = [line[3:] for line in git("status", "--porcelain", "--untracked-files=all").splitlines() if line]
    if changed:
        shown = ", ".join(changed[:5]) + (f" and {len(changed) - 5} more" if len(changed) > 5 else "")
        raise RecipeRefusal(
            f"{repository} has uncommitted changes or untracked files ({shown}); a build records the commit it "
            "ran at, so commit or remove them"
        )
    return git("describe", "--tags", "--always").strip()


def pinning_store(path: Path) -> Path:
    """The published Store that pins a panel's autosome inputs: the LD Store `path` (`<root>/hgdp1kgp-v2-<P>-k10.store`)
    when there is one, else the panel's Genotype Store beside the others, `<root>/hgdp1kgp-v2-<P>/<same name>`. The
    AFR, AMR, EAS and SAS LD Stores were deleted (27 Nov 2026); the Genotype Stores pin the same files."""
    nested = path.parent / path.name.removesuffix(f"-k{K}.store") / path.name
    return nested if not path.exists() and nested.exists() else path


def staged_checksums(
    plan: Plan, info_runner: Runner | None, keeps: Mapping[str, str] | None = None
) -> dict[Path, str]:
    """Each staged copy's sha256, from the published LD Store's provenance through `opengwasdb ld info`.

    As build92.sh did, the pgen family and the keep file are checked against
    `source.sha256`. The PC File is not in it: an LD Store records its digest
    as `adjustment.pc_file.sha256`. A provenance without either is refused,
    naming the field. A Store with no LD Store (`pinned_by_ld_store` false: Y and MT) is checked on its
    conversion's keep alone (`keeps`, by file name, already hashed by `require_conversion_matches`), and
    the `unpinned` files of one with (the main Store's X) are not checked.
    """
    if not plan.copies:
        return {}
    staged = {source: target for source, target in plan.copies}
    checksums: dict[Path, str] = {staged[keep]: (keeps or {})[keep.name] for keep, _ in plan.conversions}
    if not plan.pinned_by_ld_store:
        return checksums
    if plan.checksums_from is None:
        raise RecipeRefusal(
            "a Genotype Store's staged inputs are checked against its LD Store's source.sha256; name the LD Stores' root"
        )
    pinning = pinning_store(plan.checksums_from)
    provenance = ld_info(pinning, runner=info_runner)
    recorded, pc_file = pinned_sha256(provenance), pc_file_sha256(provenance)
    if not isinstance(recorded, dict):
        raise RecipeRefusal(f"{pinning} records no source.sha256 or pinned files: the staged copies cannot be checked")
    pcs = Path(argv_values(plan.build, "--pcs")[0])
    for _, target in plan.copies:
        if target.name in plan.unpinned:
            continue
        if target == pcs:
            if not isinstance(pc_file, str):
                raise RecipeRefusal(f"{plan.checksums_from} records no adjustment.pc_file.sha256 to check {target.name}")
            checksums[target] = pc_file
        elif target.name in recorded:
            checksums[target] = recorded[target.name]
    unread = [target.name for _, target in plan.copies if target not in checksums and target.name not in plan.unpinned]
    if unread:
        raise RecipeRefusal(f"{plan.checksums_from} read no {', '.join(unread)}: its source.sha256 cannot check them")
    return checksums


def _made_by_staging(plan: Plan) -> list[Path]:
    """The directories staging will make: each target's ancestors that do not exist yet, deepest first."""
    made: set[Path] = set()
    for _, target in plan.copies:
        for directory in target.parents:
            if directory.exists():
                break
            made.add(directory)
    return sorted(made, key=lambda path: len(path.parts), reverse=True)


def build_store(
    plan: Plan,
    ld_root: Path,
    ld_id: str,
    *,
    run: CommandRunner = run_command,
    info_runner: Runner | None = None,
    version: str | None = None,
    environment: str | None = None,
    size: Callable[[Path], int] = store_size_on_disk,
    copy: Copier = stage_copy,
) -> Written:
    """Stage, build, validate, and write `ld_id`'s record with the build's `rebuild`.

    It refuses, before running anything, what `refuse_before_recording` does. A
    staged copy whose sha256 is not the LD Store's refuses the build, and the
    copies staged so far are removed.
    """
    read = [Path(value) for flag, value in argv_options(plan.build) if flag in ("--pgen", "--keep", "--pcs")]
    for path in argv_values(plan.build, byte_genome.FLAG):
        require_byte_genome(Path(path))
    # What the inputs say of themselves comes first, so a refusal names it and not a dirty checkout.
    if plan.sex_psam is not None:
        staged = {target: source for source, target in plan.copies}
        require_x_sex(staged[plan.sex_psam], staged[Path(argv_values(plan.build, "--keep")[0])])
    keeps = require_conversion_matches(plan)
    require_lender(plan, info_runner)
    recording = refuse_before_recording(
        plan.store, [source for source, _ in plan.copies] if plan.copies else read,
        staged=[target for _, target in plan.copies], ld_root=Path(ld_root), ld_id=ld_id,
        version=version, environment=environment,
    )
    checksums = staged_checksums(plan, info_runner, keeps)
    # Every target was refused above if it existed, so whatever is at one now, a partial copy
    # included, staging made; so are the directories `_made_by_staging` names. Nothing else is removed.
    made = _made_by_staging(plan)
    try:
        for source, target in plan.copies:
            copy(source, target, checksums.get(target))
    except (RecipeRefusal, OSError):
        for _, target in plan.copies:
            if target.exists() or target.is_symlink():
                target.unlink()
        for directory in made:
            if directory.is_dir():
                directory.rmdir()
        raise
    run_in_environment(plan.commands, plan.store, run)
    return write_record(
        ld_root, ld_id, plan.store, runner=info_runner, size=size,
        rebuild=rebuild_section(plan.commands, *recording, plan.script)
    )
