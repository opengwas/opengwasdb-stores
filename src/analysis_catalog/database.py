"""Write one catalog version: the SQLite database and its TSV exports (ADR 0039).

Every version is a full build into a fresh database, never an in-place update.
The TSV exports are read back from the tables, so they hold exactly their rows.
A NULL is an empty cell.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from analysis_catalog import BUILDER_VERSION, coverage, imputation, silhouettes
from analysis_catalog.columns import (
    ANALYSIS_COLUMNS, COUNT_DIMENSIONS, DDL, EXCLUSIONS_COLUMNS, IMPUTATION_COLUMNS, INDEXES, LD_RESOURCES_COLUMNS, SEARCH,
    STORE_COLUMNS, quoted,
)
from analysis_catalog.policy import LISTED, PLACEHOLDER, POLICY, REFUSED, Decision, RefusedRow

DATABASE = "catalog.sqlite"
STORES_TSV = "stores.tsv"
ANALYSES_TSV = "analyses.tsv.gz"
# The website reads the database over HTTP range requests, one page or more per
# round trip, so larger pages mean fewer trips (ADR 0041).
PAGE_SIZE = 32768


#: What is read from a built Store beforehand, by `pixi run silhouettes` (#424).
Drawing = silhouettes.Silhouettes | imputation.Imputation | coverage.Coverage


def write_database(
    path: Path,
    decisions: Iterable[Decision],
    *,
    version: str,
    built_at: str,
    registry_commit: str | None,
    ld_rows: Iterable[Mapping],
    drawn: Mapping[str, tuple[str | None, Drawing]] | None = None,
) -> tuple[Decision, ...]:
    """Write the database, taking `decisions` one at a time, and return the final ones.

    Each Store's rows are inserted as its decision arrives, so no more than one
    Store's manifest is held. A Store whose rows turn out to hold a value the
    columns cannot store is rolled back whole and recorded as refused. `drawn` is each
    Store's silhouettes, imputation summaries and coverage (`build.drawings_of`) with the release they were read from (#424).
    """
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("PRAGMA synchronous = OFF")
        # Only takes effect before the first table is created.
        connection.execute(f"PRAGMA page_size = {PAGE_SIZE}")
        for statement in DDL:
            connection.execute(statement)
        connection.execute("BEGIN")
        final: list[Decision] = []
        for decision in decisions:
            final.append(_write_store(connection, decision))
        # The rows of `ld-resources.tsv`, from the one owner (`ld_registry.index.resource_rows`): the
        # caller refuses the build on an invalid record. Each value is the registry's own typed value,
        # `None` as NULL (#537).
        _insert(connection, "ld_resources", LD_RESOURCES_COLUMNS, [tuple(row[column] for column in LD_RESOURCES_COLUMNS) for row in ld_rows])
        for name, (release_id, found) in (drawn or {}).items():
            store_id = name.partition("/")[2]
            if isinstance(found, imputation.Imputation):
                _write_imputation(connection, store_id, release_id, found)
            elif isinstance(found, coverage.Coverage):
                _write_coverage(connection, store_id, release_id, found)
            else:
                _write_silhouettes(connection, store_id, release_id, found)
        _derive(connection)
        connection.executemany(
            "INSERT INTO selection (store_id, decision, reason) VALUES (?, ?, ?)",
            [(d.store_id, d.decision, d.reason) for d in final],
        )
        connection.executemany(
            "INSERT INTO catalog_meta (key, value) VALUES (?, ?)",
            [
                ("version", version),
                ("built_at", built_at),
                ("registry_commit", registry_commit),
                ("builder_version", BUILDER_VERSION),
                ("serving_policy", json.dumps(list(POLICY))),
                ("silhouette_layout", silhouettes.layout()),
            ],
        )
        connection.execute("COMMIT")
        # Merging the search index frees the pages its segments held. A reader over
        # HTTP range requests would fetch them as part of the ranges it asks for.
        if connection.execute("PRAGMA freelist_count").fetchone()[0]:
            connection.execute("VACUUM")
        return tuple(final)
    finally:
        connection.close()


def _write_store(connection: sqlite3.Connection, decision: Decision) -> Decision:
    """Insert a listed or placeholder Store's rows; refuse it, and write none of them, on a bad value."""
    if decision.decision not in (LISTED, PLACEHOLDER) or decision.store is None:
        return Decision(decision.store_id, decision.decision, decision.reason)
    connection.execute("SAVEPOINT store")
    try:
        _insert(connection, "stores", STORE_COLUMNS, [decision.store])
        _insert(connection, "analyses", ANALYSIS_COLUMNS, decision.analyses)
        _insert(connection, "exclusions", EXCLUSIONS_COLUMNS,
                [(decision.store_id, reason, n) for reason, n in sorted(decision.exclusions.items())])
    except RefusedRow as exc:
        connection.execute("ROLLBACK TO store")
        connection.execute("RELEASE store")
        return Decision(decision.store_id, REFUSED, str(exc))
    connection.execute("RELEASE store")
    return Decision(decision.store_id, decision.decision, decision.reason)


def _write_silhouettes(
    connection: sqlite3.Connection, store_id: str, release_id: str | None, found: silhouettes.Silhouettes
) -> None:
    """A Store's silhouettes and observed counts, for the Analyses the Catalog has; none when its path holds
    another release (#627)."""
    connection.executemany(
        "UPDATE analyses SET n_observed = ? WHERE id = ? AND store_id IN "
        "(SELECT store_id FROM stores WHERE release_id IS NULL OR release_id = ?)",
        ((n, f"{store_id}:{analysis_id}", release_id) for analysis_id, n in found.counts()),
    )
    connection.executemany(
        "INSERT INTO silhouettes (id, bins, leads) SELECT a.id, ?, ? FROM analyses a JOIN stores s USING (store_id) "
        "WHERE a.id = ? AND (s.release_id IS NULL OR s.release_id = ?)",
        ((bins, leads, f"{store_id}:{analysis_id}", release_id) for analysis_id, bins, leads in found.rows()),
    )


def _write_imputation(
    connection: sqlite3.Connection, store_id: str, release_id: str | None, found: imputation.Imputation
) -> None:
    """A Store's imputation summaries, under the same conditions as its silhouettes."""
    places = ", ".join("?" * (len(IMPUTATION_COLUMNS) - 1))
    connection.executemany(
        f"INSERT INTO imputation_quality SELECT a.id, {places} FROM analyses a JOIN stores s USING (store_id) "
        "WHERE a.id = ? AND (s.release_id IS NULL OR s.release_id = ?)",
        ((*values, f"{store_id}:{analysis_id}", release_id) for analysis_id, *values in found.rows()),
    )


def _write_coverage(connection: sqlite3.Connection, store_id: str, release_id: str | None, found: coverage.Coverage) -> None:
    """A Store's gaps, under the same conditions as its silhouettes. An Analysis without any still has its row."""
    n_blocks = len(coverage.blocks().share)
    for analysis_id, in_gaps, uneven, gaps in found.rows():
        key = f"{store_id}:{analysis_id}"
        written = connection.execute(
            "INSERT INTO coverage SELECT a.id, ?, ?, ? FROM analyses a JOIN stores s USING (store_id) "
            "WHERE a.id = ? AND (s.release_id IS NULL OR s.release_id = ?)", (n_blocks, in_gaps, uneven, key, release_id))
        if written.rowcount:
            connection.executemany("INSERT INTO coverage_gaps VALUES (?, ?, ?, ?)", ((key, *gap) for gap in gaps))


def _derive(connection: sqlite3.Connection) -> None:
    """Counts, indexes and the full-text index, all over listed Analyses only."""
    for dimension, expression in COUNT_DIMENSIONS.items():
        connection.execute(
            "INSERT INTO counts (dimension, value, n_analyses) "
            f"SELECT ?, {expression}, COUNT(*) FROM analyses a JOIN stores s USING (store_id) "
            "WHERE a.listed = 1 GROUP BY 2",
            (dimension,),
        )
    for statement in (*INDEXES, *SEARCH):
        connection.execute(statement)


def _insert(
    connection: sqlite3.Connection, table: str, columns: dict[str, str], rows: Iterable[tuple]
) -> None:
    names = ", ".join(quoted(name) for name in columns)
    marks = ", ".join("?" for _ in columns)
    connection.executemany(f"INSERT INTO {table} ({names}) VALUES ({marks})", rows)


def write_exports(version_dir: Path) -> None:
    """`stores.tsv` and `analyses.tsv.gz`: the tables' rows in key order."""
    connection = sqlite3.connect(f"file:{version_dir / DATABASE}?mode=ro", uri=True)
    try:
        with open(version_dir / STORES_TSV, "w", encoding="utf-8", newline="") as handle:
            _write_table(connection, "stores", "store_id", handle)
        with open(version_dir / ANALYSES_TSV, "wb") as raw:
            # mtime 0 and no filename: the same rows give the same bytes.
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as zipped:
                with io.TextIOWrapper(zipped, encoding="utf-8", newline="") as handle:
                    _write_table(connection, "analyses", "id", handle)
    finally:
        connection.close()


def _write_table(connection: sqlite3.Connection, table: str, key: str, handle: io.TextIOBase) -> None:
    cursor = connection.execute(f"SELECT * FROM {table} ORDER BY {key}")
    writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
    writer.writerow([column[0] for column in cursor.description])
    for row in cursor:
        writer.writerow(["" if value is None else value for value in row])
