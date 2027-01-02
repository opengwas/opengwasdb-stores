"""The catalog's tables: their columns, types and DDL (ADR 0039, epic #313).

Store-level facts live in `stores` once and are never repeated per Analysis. The
derived columns, counts, indexes and full-text index are built after the rows
are in (`INDEXES`, `SEARCH`), which is faster than maintaining them per insert.
"""

from __future__ import annotations

from analysis_catalog import ancestry_estimates
from ld_registry.rows import COLUMN_TYPES

# column -> SQLite type, in table order.
STORE_COLUMNS: dict[str, str] = {
    "store_id": "TEXT PRIMARY KEY",
    "label": "TEXT",
    "description": "TEXT",
    "status": "TEXT",
    "superseded_by": "TEXT",
    "access_posture": "TEXT",
    "layout": "TEXT",
    "completion_state": "TEXT",
    "reference_assembly": "TEXT",
    "association_coverage": "TEXT",
    "n_analyses": "INTEGER",
    "n_variants": "INTEGER",
    "n_associations": "INTEGER",
    "store_bytes": "INTEGER",
    # What the Build Recipe built into the Store (#502): 1, 0, or NULL when the
    # Validation Record does not say.
    "has_hm3": "INTEGER CHECK (has_hm3 IN (0, 1))",
    "has_rho": "INTEGER CHECK (has_rho IN (0, 1))",
    # Top-hit counts keyed by threshold, as compact JSON; NULL until
    # opengwas/opengwasdb#488 reports them, and for a Store with no top hits.
    "n_top_hits": "TEXT",
    "format_version": "TEXT",
    "opengwasdb_version": "TEXT",
    "source_snapshot_id": "TEXT",
    "accepted_at": "TEXT",
    "validated_at": "TEXT",
    "notes": "TEXT",
    # The release_id the Validation Record served (#627), so a reader pinned to
    # this catalog version can refuse a Store that now holds another release.
    "release_id": "TEXT",
    # The LD Panel its imputed associations were completed against, an `ld_id` of `ld_resources`, from the
    # built Store's manifest.json (#424). NULL where none is recorded, and in an Observed-Only Store.
    "completion_panel": "TEXT",
}

# The Release Manifest columns the catalog carries, in table order, after `id`,
# `store_id`, `analysis_id` and `status`. A column a bundle lacks is NULL.
MANIFEST_COLUMNS: dict[str, str] = {
    "analysis_label": "TEXT",
    "source_label": "TEXT",
    "source_analysis_id": "TEXT",
    "trait_ontology_id": "TEXT",
    "trait_ontology_label": "TEXT",
    "trait_ontology_mapping_method": "TEXT",
    "tissue": "TEXT",
    "context": "TEXT",
    "trait_chr": "TEXT",
    "trait_bp": "INTEGER",
    "assigned_ancestry": "TEXT",
    "ancestry_assignment_method": "TEXT",
    "source_ancestry_label": "TEXT",
    "sample_size_kind": "TEXT",
    "sample_size_scope": "TEXT",
    "sample_size": "INTEGER",
    "n_cases": "INTEGER",
    "n_controls": "INTEGER",
    "stored_effect_scale": "TEXT",
    "original_effect_scale": "TEXT",
    "original_sd": "REAL",
    "original_sd_method": "TEXT",
    "maf_threshold": "REAL",
    "info_score_threshold": "REAL",
    "license": "TEXT",
    "publication_doi": "TEXT",
    "publication_pmid": "TEXT",
    "consortium": "TEXT",
    "first_author": "TEXT",
}

# Per-Analysis measurements written by Store Release Build into the built Store's
# own analyses.tsv, not the Release Bundle's manifest (#616). A missing Store,
# column or cell is NULL; it is never replaced by a Release Manifest value.
STORE_ANALYSIS_COLUMNS: dict[str, str] = {
    "completion_observed_maf_floor": "REAL",
    "completion_n_below_floor_total": "INTEGER",
    "observed_maf_floor": "REAL",
    "n_loci_5e8": "INTEGER",
    "n_unclumped_5e8": "INTEGER",
    # Every association at or below each threshold, imputed ones included and unclumped, and the
    # associations Reference Completion filled in: NULL, not 0, in an Observed-Only Store (#424).
    "n_hits_5e8": "INTEGER",
    "n_hits_5e6": "INTEGER",
    "n_hits_5e4": "INTEGER",
    "completion_n_imputed_total": "INTEGER",
    # Where the Analysis's frequencies came from, `study` or `reference_panel` (some or all
    # the LD panel's), and the fraction of its scanned rows with a P value whose SE was derived
    # from P (opengwasdb ADRs 0123, 0124; #643). The effect-consistency scan counts stay in the Store.
    "eaf_source": "TEXT",
    "se_from_p_value": "REAL",
    # What the effect means beyond its scale (ADR 0047, opengwasdb ADR 0128): the unit of one in
    # `source_units`, whether it is additive or an interaction and with which exposure, and how it was
    # derived. NULL is not known, never `additive` or `direct`. No Analysis is left out for them.
    "effect_unit": "TEXT",
    "effect_type": "TEXT",
    "effect_exposure": "TEXT",
    "effect_exposure_unit": "TEXT",
    "effect_derivation": "TEXT",
    # The build's checks of the source (opengwasdb store-format 9.1, 9.2; #424): its frequencies against a
    # reference's, which shows they are of the allele named, and its effect / SE against its own P values.
    # `unverified` and `skipped` are checks that could not be made, never passes. NULL: built before the check.
    "eaf_orientation": "TEXT",
    "effect_consistency": "TEXT",
    "effect_consistency_reason": "TEXT",
    # How well Reference Completion's model fits the observed Z-scores it was fitted to, the median over LD
    # blocks: not its accuracy on variants it has not seen.
    "completion_median_pearson_r": "REAL",
}

# Release Manifest columns the built release decides, so its own analyses.tsv
# overrides the manifest's cell when that table is the registered release (#618):
# the generator emits `analysis_level` for every row, and the engine marks
# `variant_level` the Analyses whose per-variant N it stored (opengwasdb ADR 0117).
# A Store table without the column leaves the manifest's value; an empty cell is NULL.
PHYSICAL_MANIFEST_COLUMNS: dict[str, frozenset[str]] = {
    "sample_size_scope": frozenset({"analysis_level", "variant_level"}),
}

# Derived once at build time from the manifest columns (`policy.outcome_type`,
# `policy.trait_class`); the counts group by them.
DERIVED_COLUMNS: dict[str, str] = {
    "outcome_type": "TEXT CHECK (outcome_type IN ('binary', 'continuous'))",
    "trait_class": "TEXT NOT NULL CHECK (trait_class IN ('phenotype', 'molecular'))",
    "ancestry_category": "TEXT",
    # 1 when the Release Manifest had no `analysis_label` and `source_label` stands in for it.
    "label_from_source": "INTEGER NOT NULL CHECK (label_from_source IN (0, 1))",
    # What the stored scale means where a recorded effect-scale correction says more than its code
    # (`policy.effect_scale_notes`): "per SD, estimated from the study's SEs" for an Analysis whose latest
    # correction divided it by the SD its own SEs imply (`divide_sd`, #643); NULL otherwise.
    "effect_scale_note": "TEXT",
    # The codes of what was corrected, space-separated, and `GRCh37` where the source's positions were converted
    # from it (`analysis_catalog.corrections`, #424). NULL: none recorded.
    "corrections": "TEXT",
    "lifted_from": "TEXT CHECK (lifted_from IN ('GRCh37'))",
    # The licence's commercial use, from the licence tables (`ogstores.licences`, #647), and where `license`
    # came from: the Store's own cell, or the table where the cell is its collection's old blanket text.
    # NULL where no table describes the licence shown.
    "license_commercial_use": "TEXT CHECK (license_commercial_use IN ('yes', 'no', 'unclear'))",
    "license_source": "TEXT CHECK (license_source IN ('analyses.tsv', 'licence_table'))",
    # Where `analysis_label` came from: the bundle, or the reviewed label that replaces it until a
    # correction carries it (`analysis_catalog.descriptions`, #698). NULL with no label.
    "label_source": "TEXT CHECK (label_source IN ('analyses.tsv', 'description_table'))",
    # The ancestry groups of a study its source does not record as of the Assigned Ancestry alone, and the
    # share of its participants recorded as that ancestry, both from the reviewed table (#696). NULL groups:
    # no mixture is recorded, which does not say there is none. NULL share beside groups: not known.
    "ancestry_groups": "TEXT",
    "assigned_ancestry_share": "REAL CHECK (assigned_ancestry_share > 0 AND assigned_ancestry_share < 1)",
    # The year and what it is, from the year tables (`analysis_catalog.years`, #424): the paper's, the one
    # the source's record gives the study, or the one the source released the collection in. Never when the
    # Analysis was run. Both are NULL when the year is not known.
    # The associations the source reported and the Store holds, imputed ones not included: counted from the
    # Store by `pixi run silhouettes` (`analysis_catalog.silhouettes`, #424). NULL until that has run.
    "n_observed": "INTEGER",
    "year": "INTEGER CHECK ((year IS NULL) = (year_kind IS NULL))",
    "year_kind": "TEXT CHECK (year_kind IN ('published', 'recorded', 'released'))",
    # The shares of ancestry the allele frequencies were fitted as (`analysis_catalog.ancestry_estimates`, #424):
    # not shares of participants. All seven are NULL where there is no sound fit, and total 1 where there is.
    **dict.fromkeys(ancestry_estimates.COLUMNS, "REAL"),
}

ANALYSIS_COLUMNS: dict[str, str] = {
    "id": "TEXT PRIMARY KEY",
    "store_id": "TEXT NOT NULL REFERENCES stores(store_id)",
    "analysis_id": "TEXT NOT NULL",
    "status": "TEXT NOT NULL",
    # 1 for an Analysis of a listed Store, 0 for a placeholder row.
    "listed": "INTEGER NOT NULL CHECK (listed IN (0, 1))",
    **MANIFEST_COLUMNS,
    **STORE_ANALYSIS_COLUMNS,
    **DERIVED_COLUMNS,
}

# The LD Store Registry's columns in its order, typed by `ld_registry.rows.COLUMN_TYPES`,
# which refuses a column without a type. A missing value is NULL, never 0 or '' (#537).
_LD_SQL_TYPES = {"text": "TEXT", "integer": "INTEGER", "real": "REAL"}
LD_RESOURCES_COLUMNS: dict[str, str] = {
    column: (
        "TEXT PRIMARY KEY" if column == "ld_id"
        # 1 for the record that declares itself its ancestry's default.
        else 'INTEGER CHECK ("default" IN (1))' if column == "default"
        else _LD_SQL_TYPES[kind]
    )
    for column, kind in COLUMN_TYPES.items()
}

# The columns a listing can be sorted or filtered by, each with an index on (column, id) for
# `ORDER BY col, id` and keyset paging. `id` itself has a partial index of its own
# (`INDEXES`): the primary key covers placeholder rows too, so it cannot serve a
# listing of listed rows alone.
SORTABLE_COLUMNS: tuple[str, ...] = (
    "store_id", "analysis_label", "trait_ontology_label", "assigned_ancestry", "tissue",
    "stored_effect_scale", "sample_size", "ancestry_category", "outcome_type", "trait_class",
)

# The dimensions `counts` holds, and the SQL expression each groups the listed Analyses by.
COUNT_DIMENSIONS: dict[str, str] = {
    "store": "a.store_id",
    "ancestry": "a.ancestry_category",
    "tissue": "a.tissue",
    "effect_scale": "a.stored_effect_scale",
    "outcome_type": "a.outcome_type",
    "trait_class": "a.trait_class",
    "coverage": "s.association_coverage",
}


def quoted(name: str) -> str:
    """A column name as an SQL identifier: `default` is a keyword."""
    return '"' + name.replace('"', '""') + '"'


def _create(table: str, columns: dict[str, str], suffix: str = "", key: str = "") -> str:
    """`key` is the primary key of a table whose key is more than one column."""
    body = ",\n    ".join([*(f"{quoted(name)} {kind}" for name, kind in columns.items()), *([f"PRIMARY KEY ({key})"] if key else [])])
    return f"CREATE TABLE {table} (\n    {body}\n){suffix}"


EXCLUSIONS_COLUMNS: dict[str, str] = {
    "store_id": "TEXT NOT NULL REFERENCES stores(store_id)", "reason": "TEXT NOT NULL", "n_analyses": "INTEGER NOT NULL",
}

#: An Analysis's imputed associations in one band of the panel's minor allele frequency (`analysis_catalog.imputation`, #424).
IMPUTATION_COLUMNS: dict[str, str] = {
    "id": "TEXT NOT NULL REFERENCES analyses(id)", "maf_from": "REAL NOT NULL", "maf_to": "REAL NOT NULL",
    "n": "INTEGER NOT NULL", "r2_mean": "REAL NOT NULL", "r2_p5": "REAL NOT NULL", "r2_p25": "REAL NOT NULL",
    "r2_p50": "REAL NOT NULL", "r2_p75": "REAL NOT NULL", "r2_p95": "REAL NOT NULL",
}

#: Whether an Analysis that covers the genome was found to have regions with almost no observed associations
#: (`analysis_catalog.coverage`, #424), and where they are.
COVERAGE_COLUMNS: dict[str, str] = {
    "id": "TEXT PRIMARY KEY REFERENCES analyses(id)", "blocks_checked": "INTEGER NOT NULL",
    "blocks_in_gaps": "INTEGER NOT NULL", "uneven": "INTEGER NOT NULL CHECK (uneven IN (0, 1))",
}
GAP_COLUMNS: dict[str, str] = {
    "id": "TEXT NOT NULL REFERENCES coverage(id)", "chromosome": "TEXT NOT NULL",
    "start_mb": "INTEGER NOT NULL", "end_mb": "INTEGER NOT NULL",
}

DDL: tuple[str, ...] = (
    _create("stores", STORE_COLUMNS),
    _create("analyses", ANALYSIS_COLUMNS),
    # Few rows, clustered by id in the table's own b-tree: a lookup by `ld_id` reads
    # the table alone, with no separate key index to fetch (ADR 0041).
    _create("ld_resources", LD_RESOURCES_COLUMNS, " WITHOUT ROWID"),
    # Apart from `analyses`, whose rows the Data API returns whole: two zlib-compressed bytes per slice of the
    # genome, its height and its Clump Leads, drawn as `catalog_meta.silhouette_layout` says (`analysis_catalog.silhouettes`, #424).
    _create("silhouettes", {"id": "TEXT PRIMARY KEY REFERENCES analyses(id)", "bins": "BLOB NOT NULL",
                            "leads": "BLOB NOT NULL"}, " WITHOUT ROWID"),
    _create("imputation_quality", IMPUTATION_COLUMNS, " WITHOUT ROWID", key="id, maf_from"),
    _create("coverage", COVERAGE_COLUMNS, " WITHOUT ROWID"),
    _create("coverage_gaps", GAP_COLUMNS, " WITHOUT ROWID", key="id, chromosome, start_mb"),
    # The Analyses each listed Store left out, by reason (`analysis_catalog.corrections`, #424).
    _create("exclusions", EXCLUSIONS_COLUMNS),
    _create("selection", {
        "store_id": "TEXT PRIMARY KEY",
        "decision": "TEXT NOT NULL CHECK (decision IN ('listed', 'placeholder', 'excluded', 'refused'))",
        "reason": "TEXT NOT NULL",
    }),
    _create("catalog_meta", {"key": "TEXT PRIMARY KEY", "value": "TEXT"}),
    _create("counts", {"dimension": "TEXT NOT NULL", "value": "TEXT", "n_analyses": "INTEGER NOT NULL"}),
    "CREATE VIEW listed_analyses AS SELECT * FROM analyses WHERE listed = 1",
)

# The columns of opengwas.io's Data page results table (ADR 0041).
RESULTS_COLUMNS: tuple[str, ...] = (
    "id", "store_id", "analysis_label", "ancestry_category", "sample_size",
    "trait_class", "outcome_type", "tissue",
)


def _covering_index(name: str, *sort: str) -> str:
    """A partial index in `sort` order that also holds every other results column.

    A page of results is then read from the index alone, with no trip to the
    table per row (ADR 0041). `sort` items are columns, optionally `DESC`.
    """
    keys = {item.split()[0] for item in sort}
    columns = [*sort, *(column for column in RESULTS_COLUMNS if column not in keys)]
    return f"CREATE INDEX {name} ON analyses ({', '.join(columns)}) WHERE listed = 1"


# Partial indexes over listed rows: a placeholder row costs a listing nothing.
# Queries go through `listed_analyses`, which carries `listed = 1`.
INDEXES: tuple[str, ...] = (
    *(
        f"CREATE INDEX analyses_by_{column} ON analyses ({column}, id) WHERE listed = 1"
        for column in SORTABLE_COLUMNS
    ),
    "CREATE INDEX analyses_by_id ON analyses (id) WHERE listed = 1",
    "CREATE INDEX analyses_by_region ON analyses (trait_chr, trait_bp, id) WHERE listed = 1",
    "CREATE INDEX counts_lookup ON counts (dimension, value)",
    # The Data page's two default listings, by name and largest first. Their names
    # are a contract with the website, which asks for them with `INDEXED BY` (ADR 0041).
    _covering_index("analyses_browse_by_label", "analysis_label", "id"),
    # Stored largest-first, so the page's default order is a forward read.
    _covering_index("analyses_browse_by_sample_size", "sample_size DESC", "id DESC"),
)

# What a search matches against (ADR 0039, and ADR 0041 for the two IDs).
SEARCH_COLUMNS: tuple[str, ...] = (
    "analysis_label", "trait_ontology_label", "consortium", "first_author", "analysis_id", "source_analysis_id",
)

# External-content full-text index over a listed-only view that exposes the `analyses` rowid, so
# `rebuild` and `integrity-check` agree with what is indexed.
SEARCH: tuple[str, ...] = (
    f"CREATE VIEW listed_search_content AS SELECT rowid AS analysis_rowid, {', '.join(SEARCH_COLUMNS)} "
    "FROM analyses WHERE listed = 1",
    f"CREATE VIRTUAL TABLE analysis_search USING fts5({', '.join(SEARCH_COLUMNS)}, "
    "content='listed_search_content', content_rowid='analysis_rowid')",
    "INSERT INTO analysis_search(analysis_search) VALUES('rebuild')",
    # `rebuild` leaves the index in several segments, and a search reads every one;
    # merged into one, a search reads fewer pages (ADR 0041).
    "INSERT INTO analysis_search(analysis_search) VALUES('optimize')",
)
