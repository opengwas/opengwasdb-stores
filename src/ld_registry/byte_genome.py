"""The two paths an explicit Byte Genome gives the LD engine."""

from pathlib import Path

FLAG = "--byte-genome"
SOURCE_KEY = "byte_genome"


def files(path: Path) -> tuple[Path, Path]:
    """Return the data path and its sidecar, keeping the legacy pin usable for planning."""
    try:
        from ogquery.genome import sidecar_path
    except ModuleNotFoundError as exc:
        if exc.name not in {"ogquery", "ogquery.genome"}:
            raise
        # The released legacy reader predates Byte Genome. Its Stores CLI can
        # still check and render the paths until the coordinated pin transition.
        return path, path.with_name(path.name + ".json")
    return path, sidecar_path(path)


def require_files(path: Path) -> tuple[Path, Path]:
    """Check presence; the engine opens and verifies the Byte Genome."""
    pair = files(path)
    for item in pair:
        if not item.is_file():
            raise ValueError(f"missing Byte Genome input for {FLAG}: {item}")
    return pair
