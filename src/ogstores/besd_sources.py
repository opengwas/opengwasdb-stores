"""The BESD source a `build-ragged-besd` release records: one file set, or several for one Store (#742).

`release.yaml:source_snapshot` holds one of two keys:

- `besd_prefix`: the prefix of the one file set the build reads;
- `besd_file_sets`: a list of file sets, each a mapping of `besd_prefix`, `tissue`, where its
  indels' reference alleles are known `indel_references`, and `sha256`, every file's. The build is given them as
  the table `--file-sets` reads (opengwasdb ADR 0130), which the workflow writes from this list
  under the release's `work/` directory (`paths.besd_file_sets_path`).

The files are fixed inputs outside the registry, so nothing here looks at them. The step that
builds from several checks each (`resources.check_besd_file_sets_for_step`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

BESD_COMMAND: str = "build-ragged-besd"
PREFIX_KEY: str = "besd_prefix"
FILE_SETS_KEY: str = "besd_file_sets"
FILE_SETS_FLAG: str = "file-sets"
ID_SEPARATOR_FLAG: str = "id-separator"
#: The engine's table, in its column order; the last may be blank.
COLUMNS: tuple[str, ...] = (PREFIX_KEY, "tissue", "indel_references")
REQUIRED_COLUMNS: tuple[str, ...] = COLUMNS[:2]
INDELS_KEY: str = COLUMNS[2]
#: What a release also records of a file set: each file's sha256, by `besd`, `epi`, `esi` and `indel_references`. A path
#: alone would not show that a file is another tissue's, or has been replaced, and the build would still succeed.
SHA256_KEY: str = "sha256"
#: What one file set is given as an option, and several are given in the table or, the last two, cannot have.
ONE_SET_FLAGS: tuple[str, ...] = ("tissue", "indel-references", "chain-file", "sample-size-table")
MEMBERS: tuple[str, ...] = (".esi", ".epi", ".besd")


def problems(snapshot: Any, options: Mapping[Any, Any]) -> list[str]:
    """Why `source_snapshot` and the build's `options` do not say what the build reads."""
    from ogstores.bundle import reserved_options

    snapshot = snapshot if isinstance(snapshot, Mapping) else {}
    found = []
    if reserved := reserved_options(options, (FILE_SETS_FLAG,)):
        found.append(
            f"build.options must not set {reserved}; --{FILE_SETS_FLAG} is given when release.yaml "
            f"declares source_snapshot.{FILE_SETS_KEY}"
        )
    if FILE_SETS_KEY not in snapshot:
        prefix = snapshot.get(PREFIX_KEY)
        if not isinstance(prefix, str) or not prefix.strip():
            found.append(
                f"release.yaml requires a non-empty string 'source_snapshot.{PREFIX_KEY}' for {BESD_COMMAND}, "
                f"or a list 'source_snapshot.{FILE_SETS_KEY}'"
            )
        return found
    if PREFIX_KEY in snapshot:
        found.append(f"release.yaml source_snapshot declares both {PREFIX_KEY} and {FILE_SETS_KEY}; a build reads one")
    if one_set := reserved_options(options, ONE_SET_FLAGS):
        found.append(f"build.options must not set {one_set}: a build of source_snapshot.{FILE_SETS_KEY} does not take it")
    if id_separator(options) is None:
        # The engine's default, `::`, is refused by this registry's Analysis id rule.
        found.append(
            f"build.options must declare {ID_SEPARATOR_FLAG}, which joins a probe and its tissue in an Analysis id: "
            "a string of letters, digits, '.', '_' and '-'"
        )
    return found + _list_problems(snapshot[FILE_SETS_KEY])


def id_separator(options: Mapping[Any, Any]) -> str | None:
    """The separator the recipe declares, or None where it declares none an Analysis id could hold."""
    from ogstores.bundle import normalize_option_key

    # `id-separator=--` is the flag and its value in one key, which the engine would take after a plain one.
    declared = [
        value if normalize_option_key(key) == ID_SEPARATOR_FLAG else None
        for key, value in options.items() if normalize_option_key(key).split("=", 1)[0] == ID_SEPARATOR_FLAG
    ]
    usable = len(declared) == 1 and isinstance(declared[0], str) and re.fullmatch(r"[A-Za-z0-9._-]+", declared[0])
    return declared[0] if usable else None


def _list_problems(sets: Any) -> list[str]:
    where = f"release.yaml source_snapshot.{FILE_SETS_KEY}"
    if not isinstance(sets, Sequence) or isinstance(sets, str) or not sets:
        return [f"{where} must be a list of at least one file set"]
    found: list[str] = []
    seen: set[tuple[str, str]] = set()
    for number, entry in enumerate(sets, start=1):
        if not isinstance(entry, Mapping) or not set(REQUIRED_COLUMNS) <= set(entry) <= {*COLUMNS, SHA256_KEY}:
            found.append(f"{where}[{number}] must be a mapping of {', '.join(REQUIRED_COLUMNS)} and, optionally, {INDELS_KEY}")
            continue
        sums, files = entry.get(SHA256_KEY), checksum_names(entry)
        if not isinstance(sums, Mapping) or set(sums) != set(files) or not all(
            isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) for value in sums.values()
        ):
            found.append(f"{where}[{number}].{SHA256_KEY} must be a mapping of {', '.join(files)} to each file's sha256")
        for key, value in ((key, entry[key]) for key in COLUMNS if key in entry):
            if not isinstance(value, str) or not value or value != value.strip() or set(value) & set('\t\r\n"'):
                found.append(f"{where}[{number}].{key} {value!r} is not a plain, non-empty string")
            elif key != "tissue" and not value.startswith("/"):
                found.append(f"{where}[{number}].{key} {value!r} is not an absolute path")
        for key in REQUIRED_COLUMNS:
            if (key, str(entry[key])) in seen:
                found.append(f"{where}[{number}] names {key} {entry[key]} again")
            seen.add((key, str(entry[key])))
    return found


def file_sets(snapshot: Any) -> list[Mapping[str, Any]] | None:
    """The file sets a checked `source_snapshot` lists, or None when it names one prefix."""
    return list(snapshot[FILE_SETS_KEY]) if isinstance(snapshot, Mapping) and FILE_SETS_KEY in snapshot else None


def checksum_names(entry: Mapping[str, Any]) -> dict[str, Path]:
    """The files of one file set, by the name `sha256` gives each: its members and its indel table."""
    return {
        **{suffix.removeprefix("."): Path(f"{entry[PREFIX_KEY]}{suffix}") for suffix in MEMBERS},
        **({INDELS_KEY: Path(str(entry[INDELS_KEY]))} if INDELS_KEY in entry else {}),
    }


def input_files(sets: Sequence[Mapping[str, Any]]) -> list[Path]:
    """Every file the build of `sets` reads."""
    return [path for entry in sets for path in checksum_names(entry).values()]


def table_text(sets: Sequence[Mapping[str, Any]]) -> str:
    """The table `--file-sets` reads."""
    return "".join(
        "\t".join(cells) + "\n" for cells in (COLUMNS, *([entry.get(column, "") for column in COLUMNS] for entry in sets))
    )
