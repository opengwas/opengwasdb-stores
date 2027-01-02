#!/usr/bin/env python3
"""Store Release Build imports nothing from Manifest Generation (#249, ADR 0035).

The two workflows meet only at the Release Bundle. Store Release Build is
`src/ogstores`, `workflow/Snakefile` and `workflow/release.py`; Manifest
Generation is the `manifest_generation` package (`src/manifest_generation`).
Store Release Build may not import it, or run it by module or by path.

Store Release Build also reads nothing from the shared resolution area where
Analysis Resolution keeps Resolution Records (#284): no path under its root and
no name for it. A Resolution Record reaches a Store only through the Release
Bundle its candidate was emitted as.

Both sides may import the Release Bundle contract. The `ogstores` modules
Manifest Generation may import are listed in `CONTRACT_AND_SHARED_LAYOUT`: the
contract, and the registry layout it shares with Store Release Build.

Run from the repository root:
    python3 tests/packaging/test_boundary.py
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# What a dependency on Manifest Generation looks like as an import. `resources`
# covers `resources.generators` and anything else a generator might import.
GENERATION_MODULES = re.compile(r"^(manifest_generation|resources)(\.|$)")
# ... and as a string handed to a subprocess: `-m manifest_generation...`, or
# a path into the package or into resources/generators.
GENERATION_PATHS = re.compile(r"manifest_generation|resources/generators")

# What a reference to the shared resolution area (#284) looks like by name: its
# root, the area itself, or the resolution receipt that names its records. Its
# default location is checked by value as well, from the module that owns it.
RESOLUTION_AREA_NAMES = re.compile(r"resolution[_ -]?(root|area|receipt)", re.IGNORECASE)

# The `ogstores` modules Manifest Generation may import: the contract and the
# registry layout it shares. ADR 0035 has each side depend only on the Release
# Bundle contract, which is `bundle`. The other two are not the contract but the
# registry layout both sides write into, and the dependency on them predates
# #249: `paths` is the Store id grammar and the Artifact Root / work-root
# resolution the emitter must agree with, and `index` regenerates stores.tsv
# and STORES.md after an emit. `engine` is the one engine identity both
# workflows check against pixi.lock (#253, ADR 0035's amendment). `increment`
# is the contract's Increment Bundle half (ADR 0045, #546): `bundle.check`
# applies it, the emit writes an increment against it, and the increment route
# folds one by it. The atomic directory exchange is a shared filesystem
# primitive for Manifest Generation and Increment publication (#560). `licences`
# reads each study's licence table (#647), which generation writes `license` from
# and the Analysis Catalog shows, so both read one reader. `record_files`, stdlib only, reads and
# writes a record's table plain or zipped (ADR 0048). `besd_sources` is the contract for what a BESD
# release's `source_snapshot` holds (#742): generation writes it, and `bundle` and `plan` read it.
CONTRACT_AND_SHARED_LAYOUT = {
    "ogstores", "ogstores.bundle", "ogstores.increment", "ogstores.paths", "ogstores.index", "ogstores.engine",
    "ogstores.directory_exchange", "ogstores.licences", "ogstores.record_files", "ogstores.besd_sources",
}


# The Analysis Catalog (#323, ADR 0039) reads Release Bundles through the contract
# and the registry layout, and nothing else of `ogstores`. Nothing imports it, so
# it can move to the API's repository.
CATALOG_PACKAGE = "analysis_catalog"
# And the licence tables' reader, stdlib only, for each row's licence and commercial use (#647); and `record_files`,
# stdlib only, which reads a table plain or zipped (ADR 0048).
CATALOG_OGSTORES_SURFACE = {
    "ogstores", "ogstores.bundle", "ogstores.paths", "ogstores.licences", "ogstores.record_files",
}
# It also reads the LD Store Registry's records for its `ld_resources` table (#537, ADR 0042):
# the index's one list of rows (`ld_registry.index.resource_rows`), the record loader's errors and the
# column types (`ld_registry.rows.COLUMN_TYPES`). Of the panel reader it takes one function for its
# version, `ld_registry.panels.declaration_files`, which says which declarations to hash, and the error
# `resource_rows` raises for a panel, `PanelError`. Never the writer or the provenance reader.
CATALOG_LD_REGISTRY_SURFACE = {
    "ld_registry", "ld_registry.record", "ld_registry.rows", "ld_registry.index", "ld_registry.panels",
}


def imports_catalog(module: str) -> bool:
    return module.split(".")[0] == CATALOG_PACKAGE


def store_release_build_files() -> list[Path]:
    return sorted((REPO_ROOT / "src" / "ogstores").rglob("*.py")) + [
        REPO_ROOT / "workflow" / "release.py",
        REPO_ROOT / "workflow" / "Snakefile",
    ]


def imported_modules(source: str) -> list[str]:
    """Every module a Python source imports, by `import`, `from` or `import_module`."""
    modules: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules.append(node.module)
            modules += [f"{node.module}.{alias.name}" for alias in node.names]
        elif (
            isinstance(node, ast.Call)
            and ast.unparse(node.func).split(".")[-1] in {"import_module", "__import__"}
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            modules.append(node.args[0].value)
    return modules


def snakefile_imports(source: str) -> list[str]:
    """The Snakefile is not plain Python, so its import lines are read as text."""
    modules: list[str] = []
    for line in source.splitlines():
        match = re.match(r"^\s*from\s+([\w.]+)\s+import\s+(.+)$", line)
        if match:
            modules.append(match.group(1))
            modules += [f"{match.group(1)}.{name.split(' as ')[0].strip(' ()')}" for name in match.group(2).split(",")]
            continue
        match = re.match(r"^\s*import\s+(.+)$", line)
        if match:
            modules += [name.split(" as ")[0].strip() for name in match.group(1).split(",")]
    return modules


def code_strings(source: str) -> list[str]:
    """String constants in Python code, docstrings excluded."""
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
    ]


def code_names(source: str) -> list[str]:
    """Every identifier Python code binds or reads: names, attributes, arguments."""
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, ast.Attribute):
            names.append(node.attr)
        elif isinstance(node, ast.arg):
            names.append(node.arg)
        elif isinstance(node, ast.keyword) and node.arg:
            names.append(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
    return names


def resolution_area_references(texts: list[str], default_root: str) -> list[str]:
    return [t for t in texts if default_root in t or RESOLUTION_AREA_NAMES.search(t)]


def snakefile_code_lines(source: str) -> list[str]:
    return [line for line in source.splitlines() if not line.lstrip().startswith("#")]


def snakefile_includes(source: str) -> list[str]:
    """What a Snakefile pulls in: `include:` targets and `module` snakefiles."""
    return [
        match.group(1).strip()
        for line in snakefile_code_lines(source)
        if (match := re.match(r"^\s*(?:include|snakefile)\s*:\s*(.+)$", line))
    ]


def includes_generation(target: str) -> bool:
    return "generate.smk" in target or bool(GENERATION_PATHS.search(target))


def outside_shared_surface(
    module: str, allowed: set[str] = CONTRACT_AND_SHARED_LAYOUT, root: str = "ogstores"
) -> bool:
    """An import from package `root` (`ogstores` by default) beyond `allowed`.

    `from ogstores import bundle` names the module `ogstores.bundle`; `from
    ogstores.bundle import check` names a member of it, so a name is allowed
    when it, or its parent other than bare `ogstores`, is listed. Manifest
    Generation's surface is the default; the catalog's is `CATALOG_OGSTORES_SURFACE`.
    """
    if module.split(".")[0] != root or module in allowed:
        return False
    parent = module.rsplit(".", 1)[0]
    return parent == root or parent not in allowed


class ScannerTest(unittest.TestCase):
    """The scan finds what it looks for, so a clean result means something."""

    def test_python_imports_of_generation_are_found(self) -> None:
        source = (
            "import manifest_generation.emit\n"
            "from resources.generators.lib import emit\n"
            "from resources import generators\n"
            "importlib.import_module('manifest_generation.generate_candidate')\n"
        )
        offending = [m for m in imported_modules(source) if GENERATION_MODULES.match(m)]
        self.assertEqual(
            offending,
            [
                "manifest_generation.emit",
                "resources.generators.lib",
                "resources.generators.lib.emit",
                "resources",
                "resources.generators",
                "manifest_generation.generate_candidate",
            ],
        )

    def test_ogstores_resources_is_not_mistaken_for_generation(self) -> None:
        modules = imported_modules("from ogstores import resources\nimport ogstores.resources\n")
        self.assertEqual([m for m in modules if GENERATION_MODULES.match(m)], [])

    def test_snakefile_imports_are_found(self) -> None:
        source = "from manifest_generation import emit\nfrom ogstores import bundle, paths\nimport os\n"
        self.assertEqual(
            snakefile_imports(source),
            ["manifest_generation", "manifest_generation.emit", "ogstores", "ogstores.bundle", "ogstores.paths", "os"],
        )

    def test_a_snakefile_include_of_generation_is_found(self) -> None:
        source = (
            'include: "rules/common.smk"\n'
            'include: "generate.smk"\n'
            "# include: \"generate.smk\" (a comment)\n"
            "module gen:\n"
            '    snakefile: "../src/manifest_generation/rules.smk"\n'
        )
        self.assertEqual(
            [t for t in snakefile_includes(source) if includes_generation(t)],
            ['"generate.smk"', '"../src/manifest_generation/rules.smk"'],
        )

    def test_only_the_shared_ogstores_surface_is_allowed(self) -> None:
        allowed = [
            "ogstores", "ogstores.bundle", "ogstores.bundle.check", "ogstores.paths.artifact_root",
            "ogstores.directory_exchange.exchange", "os",
        ]
        refused = ["ogstores.plan", "ogstores.run", "ogstores.run.run_step", "ogstores.release"]
        self.assertEqual([m for m in allowed if outside_shared_surface(m)], [])
        self.assertEqual([m for m in refused if outside_shared_surface(m)], refused)

    def test_the_catalog_surface_is_narrower_than_the_shared_one(self) -> None:
        allowed = ["ogstores", "ogstores.bundle", "ogstores.bundle.check", "ogstores.paths.artifact_root", "os"]
        refused = [
            "ogstores.index", "ogstores.manifest", "ogstores.register", "ogstores.index.render_stores_tsv",
            "ogstores.directory_exchange",
        ]
        self.assertEqual([m for m in allowed if outside_shared_surface(m, CATALOG_OGSTORES_SURFACE)], [])
        self.assertEqual([m for m in refused if outside_shared_surface(m, CATALOG_OGSTORES_SURFACE)], refused)

    def test_an_import_of_the_catalog_is_found(self) -> None:
        modules = imported_modules("import analysis_catalog.build\nfrom analysis_catalog import publish\nimport analysis\n")
        self.assertEqual(
            [m for m in modules if imports_catalog(m)],
            ["analysis_catalog.build", "analysis_catalog", "analysis_catalog.publish"],
        )

    def test_a_subprocess_into_generation_is_found(self) -> None:
        strings = code_strings('"""Docs may name manifest_generation."""\nrun(["python3", "-m", "manifest_generation.emit"])\n')
        self.assertEqual([s for s in strings if GENERATION_PATHS.search(s)], ["manifest_generation.emit"])


    def test_a_reference_to_the_resolution_area_is_found(self) -> None:
        source = (
            '"""A docstring may say resolution_root."""\n'
            "RESOLUTION_ROOT = '/data/opengwasdb/work/resolution/gwas-catalog-ssf'\n"
            "def read(resolution_area): return paths.resolution_receipt\n"
            "open('/data/opengwasdb/stores')\n"
        )
        texts = code_strings(source) + code_names(source)
        self.assertEqual(
            sorted(resolution_area_references(texts, "/data/opengwasdb/work/resolution")),
            [
                "/data/opengwasdb/work/resolution/gwas-catalog-ssf",
                "RESOLUTION_ROOT",
                "resolution_area",
                "resolution_receipt",
            ],
        )


class StoreReleaseBuildBoundaryTest(unittest.TestCase):
    def test_manifest_generation_is_an_installed_package_of_this_checkout(self) -> None:
        import manifest_generation

        self.assertEqual(
            Path(manifest_generation.__file__).resolve().parent,
            REPO_ROOT / "src" / "manifest_generation",
        )

    def test_store_release_build_imports_nothing_from_manifest_generation(self) -> None:
        offenders = []
        for path in store_release_build_files():
            source = path.read_text(encoding="utf-8")
            modules = snakefile_imports(source) if path.name == "Snakefile" else imported_modules(source)
            relative = path.relative_to(REPO_ROOT)
            offenders += [f"{relative}: imports {m}" for m in modules if GENERATION_MODULES.match(m)]
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_store_release_build_runs_nothing_from_manifest_generation(self) -> None:
        offenders = []
        for path in store_release_build_files():
            source = path.read_text(encoding="utf-8")
            strings = snakefile_code_lines(source) if path.name == "Snakefile" else code_strings(source)
            relative = path.relative_to(REPO_ROOT)
            offenders += [f"{relative}: {s.strip()!r}" for s in strings if GENERATION_PATHS.search(s)]
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_store_release_build_has_no_reference_to_the_resolution_area(self) -> None:
        from manifest_generation.resolution_area import DEFAULT_RESOLUTION_ROOT

        offenders = []
        for path in store_release_build_files():
            source = path.read_text(encoding="utf-8")
            if path.name == "Snakefile":
                texts = snakefile_code_lines(source)
            else:
                texts = code_strings(source) + code_names(source)
            relative = path.relative_to(REPO_ROOT)
            offenders += [
                f"{relative}: {t.strip()!r}"
                for t in resolution_area_references(texts, str(DEFAULT_RESOLUTION_ROOT))
            ]
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_the_snakefile_includes_nothing_from_manifest_generation(self) -> None:
        snakefile = (REPO_ROOT / "workflow" / "Snakefile").read_text(encoding="utf-8")
        offenders = [t for t in snakefile_includes(snakefile) if includes_generation(t)]
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_store_release_build_reads_no_quality_check_results(self) -> None:
        """Only the contract validates `sidecars/quality_checks.tsv` (#285).

        Quality Checks decide membership before the bundle exists, and
        `analyses.tsv` already carries the decision, so Store Release Build has
        no reason to read their results. The contract is `bundle.py` and its
        Increment Bundle half, `increment.py` (ADR 0045), which checks an
        increment's sidecar as `bundle.py` checks a bundle's, and folds it in by
        appending rows and setting a drop's exclusion columns, never by reading
        a result to decide anything.
        """
        contract = {REPO_ROOT / "src" / "ogstores" / name for name in ("bundle.py", "increment.py")}
        offenders = [
            str(path.relative_to(REPO_ROOT))
            for path in store_release_build_files()
            if path not in contract and "quality_checks" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_manifest_generation_imports_only_the_shared_ogstores_surface(self) -> None:
        offenders = []
        package = REPO_ROOT / "src" / "manifest_generation"
        self.assertTrue(package.is_dir(), f"{package} is missing")
        for path in sorted(package.rglob("*.py")):
            relative = path.relative_to(REPO_ROOT)
            for module in imported_modules(path.read_text(encoding="utf-8")):
                if outside_shared_surface(module):
                    offenders.append(f"{relative}: imports {module}")
        self.assertEqual(offenders, [], "\n".join(offenders))


class AnalysisCatalogBoundaryTest(unittest.TestCase):
    def test_analysis_catalog_is_an_installed_package_of_this_checkout(self) -> None:
        import analysis_catalog

        self.assertEqual(
            Path(analysis_catalog.__file__).resolve().parent,
            REPO_ROOT / "src" / CATALOG_PACKAGE,
        )

    def test_nothing_in_ogstores_or_manifest_generation_imports_the_catalog(self) -> None:
        offenders = []
        files = store_release_build_files() + sorted((REPO_ROOT / "src" / "manifest_generation").rglob("*.py"))
        for path in files:
            source = path.read_text(encoding="utf-8")
            modules = snakefile_imports(source) if path.name == "Snakefile" else imported_modules(source)
            relative = path.relative_to(REPO_ROOT)
            offenders += [f"{relative}: imports {m}" for m in modules if imports_catalog(m)]
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_nothing_in_ogstores_or_manifest_generation_runs_the_catalog(self) -> None:
        offenders = []
        files = store_release_build_files() + sorted((REPO_ROOT / "src" / "manifest_generation").rglob("*.py"))
        for path in files:
            source = path.read_text(encoding="utf-8")
            strings = snakefile_code_lines(source) if path.name == "Snakefile" else code_strings(source)
            relative = path.relative_to(REPO_ROOT)
            offenders += [f"{relative}: {s.strip()!r}" for s in strings if CATALOG_PACKAGE in s]
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_the_catalog_imports_only_the_contract_and_the_registry_layout_from_ogstores(self) -> None:
        package = REPO_ROOT / "src" / CATALOG_PACKAGE
        self.assertTrue(package.is_dir(), f"{package} is missing")
        offenders = []
        for path in sorted(package.rglob("*.py")):
            relative = path.relative_to(REPO_ROOT)
            for module in imported_modules(path.read_text(encoding="utf-8")):
                if outside_shared_surface(module, CATALOG_OGSTORES_SURFACE) or GENERATION_MODULES.match(module):
                    offenders.append(f"{relative}: imports {module}")
        self.assertEqual(offenders, [], "\n".join(offenders))


class LdStoreRegistryBoundaryTest(unittest.TestCase):
    """`ld_registry` may import `ogstores`; `ogstores` never imports it (#536, ADR 0042).

    The Snakefile's `index` rule calls both, so it is not checked here.
    """

    def test_ogstores_never_imports_the_ld_store_registry(self) -> None:
        offenders = []
        for path in sorted((REPO_ROOT / "src" / "ogstores").rglob("*.py")):
            relative = path.relative_to(REPO_ROOT)
            offenders += [
                f"{relative}: imports {m}"
                for m in imported_modules(path.read_text(encoding="utf-8"))
                if m.split(".")[0] == "ld_registry"
            ]
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_the_ld_store_registry_never_imports_manifest_generation(self) -> None:
        """`manifest_generation` imports only from a checkout; `ld_registry` must not need one.

        og-dev-hub installs `ogstores` and `ld_registry` from git to read the LD Store Registry,
        and `manifest_generation` refuses to import from such a copy. #576 took `ACCESS_POSTURES`
        from `manifest_generation.release_config`, and every installed reader stopped importing.
        """
        offenders = []
        for path in sorted((REPO_ROOT / "src" / "ld_registry").rglob("*.py")):
            relative = path.relative_to(REPO_ROOT)
            offenders += [
                f"{relative}: imports {m}"
                for m in imported_modules(path.read_text(encoding="utf-8"))
                if m.split(".")[0] == "manifest_generation"
            ]
        self.assertEqual(offenders, [], "\n".join(offenders))


class CatalogLdRegistryBoundaryTest(unittest.TestCase):
    """`analysis_catalog` may import `ld_registry`'s readers; `ld_registry` never imports it (#537)."""

    def test_the_catalog_imports_only_the_registrys_readers(self) -> None:
        imported = set()
        for path in sorted((REPO_ROOT / "src" / CATALOG_PACKAGE).rglob("*.py")):
            imported |= {m for m in imported_modules(path.read_text(encoding="utf-8")) if m.split(".")[0] == "ld_registry"}
        self.assertTrue(imported, "the catalog reads the registry")
        outside = [m for m in imported if outside_shared_surface(m, CATALOG_LD_REGISTRY_SURFACE, "ld_registry")]
        self.assertEqual(sorted(outside), [])

    def test_the_catalogs_registry_surface_is_the_readers_only(self) -> None:
        allowed = ["ld_registry", "ld_registry.record", "ld_registry.record.InvalidRecords", "ld_registry.index.resource_rows",
                   "ld_registry.rows.COLUMN_TYPES", "ld_registry.panels.declaration_files"]
        refused = ["ld_registry.writer", "ld_registry.writer.write_record", "ld_registry.provenance"]
        self.assertEqual([m for m in allowed if outside_shared_surface(m, CATALOG_LD_REGISTRY_SURFACE, "ld_registry")], [])
        self.assertEqual(
            [m for m in refused if outside_shared_surface(m, CATALOG_LD_REGISTRY_SURFACE, "ld_registry")], refused
        )
        self.assertFalse(outside_shared_surface("os.path", CATALOG_LD_REGISTRY_SURFACE, "ld_registry"))

    def test_the_ld_store_registry_never_imports_the_catalog(self) -> None:
        offenders = []
        for path in sorted((REPO_ROOT / "src" / "ld_registry").rglob("*.py")):
            offenders += [
                f"{path.relative_to(REPO_ROOT)}: imports {m}"
                for m in imported_modules(path.read_text(encoding="utf-8"))
                if imports_catalog(m)
            ]
        self.assertEqual(offenders, [], "\n".join(offenders))


if __name__ == "__main__":
    unittest.main()
