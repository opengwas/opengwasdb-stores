"""A recorded engine command's options, read as the engine's command line reads them (#542).

`--flag value` and `--flag=value` are the same option. The record writer reads a
rebuild's inputs with it, and the rebuild reads and moves its paths with it, so
the two never disagree on which form a command may use.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from ld_registry.byte_genome import FLAG as BYTE_GENOME_FLAG, SOURCE_KEY as BYTE_GENOME_KEY


def input_flag(name: str) -> str:
    """The command option for an input named by engine provenance."""
    return BYTE_GENOME_FLAG if name == BYTE_GENOME_KEY else f"--{name}"


def options(argv: Sequence[str]) -> list[tuple[str, str]]:
    """Each option in `argv` that has a value, and that value, in order: `--flag value` and `--flag=value`."""
    found: list[tuple[str, str]] = []
    for number, argument in enumerate(argv):
        if not argument.startswith("--"):
            continue
        if "=" in argument:
            flag, value = argument.split("=", 1)
            found.append((flag, value))
        elif number + 1 < len(argv) and not argv[number + 1].startswith("--"):
            found.append((argument, argv[number + 1]))
    return found


def values(argv: Sequence[str], flag: str) -> list[str]:
    """Every value `argv` gives `flag`, in order."""
    return [value for option, value in options(argv) if option == flag]


def rewrite_values(argv: Sequence[str], rewrite: Callable[[str | None, str], str]) -> tuple[str, ...]:
    """Rewrite positionals and option values, keeping each option's spelling."""
    rewritten: list[str] = []
    flag = None
    for argument in argv:
        if argument.startswith("--"):
            flag, equals, value = argument.partition("=")
            rewritten.append(f"{flag}={rewrite(flag, value)}" if equals else flag)
            if equals:
                flag = None
        else:
            rewritten.append(rewrite(flag, argument))
            flag = None
    return tuple(rewritten)
