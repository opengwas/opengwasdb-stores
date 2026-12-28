"""Whether a saved render still carries the owner's reviewed decisions for every row in it (#643).

A render (``generate-candidate --stage render``) is bound to the reviewed decisions its
Resolution Receipt's contract recorded when it was made: each Analysis's reviewed exclusion,
effect scale (with its repair and counts), hits decision, direction check, total, column
opt-out and the rest: every table ``candidate_workflow.ROW_DECISION_TABLES`` declares (#647). ``emit --from``, ``bundle-check`` and
``publish-increment`` may meet that render later, after the owner has changed a table. Before
any accepts it, each row's recorded decisions are compared with the current ones, recomputed
from the release config the receipt was made under: the resolved path its ``resolver.config``
records, or, for a receipt from before that was recorded, the ``--config`` and each
``--collection-config`` of its ``invocation``. Any difference refuses the render, naming the
row and the table, and asks for a fresh render. A receipt whose contract did not yet record
every table (``DECISIONS_RECORDED_KEY``) cannot be compared: that is said, and a fresh render
asked for.

Only what is not yet published is held to this: a candidate or accepted Store Release and an
open Increment. A published one is history, and its tables may move on after it
(``generation_rules.render_freshness``).
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from manifest_generation import REPO_ROOT

#: The generate-candidate flags that name a release config, each a Source Collection's.
CONFIG_FLAGS: tuple[str, ...] = ("--config", "--collection-config")


def invocation_configs(invocation: str, repo_root: Path = REPO_ROOT) -> list[Path]:
    """The release configs a generate-candidate command names, relative paths against ``repo_root``."""
    try:
        tokens = shlex.split(invocation)
    except ValueError:
        return []
    found: list[Path] = []
    for index, token in enumerate(tokens):
        flag, equals, value = token.partition("=")
        if flag not in CONFIG_FLAGS:
            continue
        if not equals:
            if index + 1 >= len(tokens):
                continue
            value = tokens[index + 1]
        path = Path(value)
        found.append(path if path.is_absolute() else repo_root / path)
    return found


def _plain(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True))


def stale_decisions(
    receipts: Sequence[tuple[str, Mapping[str, Any]]],
    rows: Iterable[Mapping[str, str]],
    *,
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    """Each row whose reviewed decisions differ from the ones its receipt recorded, or why none can be compared.

    ``receipts`` are the Increment's, each with a label; ``rows`` its ``analyses.tsv`` rows. A row
    belongs to the receipt whose ``analysis_ids`` hold its source id (``source_analysis_id``, else
    its ``analysis_id``); its decisions are keyed by its ``analysis_id``, as the tables name it.
    """
    from manifest_generation import candidate_workflow
    from manifest_generation.resolution_agreement import receipt_collection

    rows = list(rows)
    errors: list[str] = []
    loaded: dict[Path, Any] = {}
    for label, receipt in receipts:
        listed = set(receipt.get("analysis_ids") or ())
        mine = [r for r in rows if (r.get("source_analysis_id") or r.get("analysis_id")) in listed]
        if not mine:
            continue
        contract = receipt.get("contract") if isinstance(receipt.get("contract"), Mapping) else {}
        recorded_tables = contract.get(candidate_workflow.DECISIONS_RECORDED_KEY)
        unrecorded = [t for t in candidate_workflow.DECISION_TABLES
                      if not isinstance(recorded_tables, list) or t not in recorded_tables]
        if unrecorded:
            errors.append(
                f"{label} was made before its receipt recorded the reviewed decisions "
                f"({', '.join(unrecorded)}) its rows were rendered under, so whether they still hold cannot "
                "be checked; render it again (#643)"
            )
            continue
        collection = receipt_collection(receipt)
        resolver = receipt.get("resolver") if isinstance(receipt.get("resolver"), Mapping) else {}
        invocation = resolver.get("invocation")
        if isinstance(resolver.get("config"), str) and resolver["config"]:
            named = Path(resolver["config"])
            paths = [named if named.is_absolute() else repo_root / named]
        else:
            paths = invocation_configs(invocation, repo_root) if isinstance(invocation, str) else []
        config = None
        for path in paths:
            if path not in loaded:
                try:
                    loaded[path] = candidate_workflow.load_candidate_configuration(path, repo_root)
                except Exception as exc:  # any refusal to load is a refusal to compare: said, never skipped
                    loaded[path] = exc
            candidate = loaded[path]
            if isinstance(candidate, Exception):
                errors.append(f"{label}: its release config {path} cannot be loaded to compare the reviewed "
                              f"decisions its rows were rendered under ({candidate})")
                continue
            if candidate.base.source_collection_id == collection:
                config = candidate
                break
        if config is None:
            errors.append(
                f"{label} names no release config for Source Collection {collection!r} that can be loaded, so "
                "the reviewed decisions its rows were rendered under cannot be compared with the current ones; "
                "render it again"
            )
            continue
        current = _plain(candidate_workflow.reviewed_decisions(config))
        for row in mine:
            analysis_id = row.get("analysis_id", "")
            for table, declared in candidate_workflow.ROW_DECISION_TABLES.items():
                recorded = (contract.get(table) or {}).get(analysis_id) if isinstance(contract.get(table), Mapping) \
                    else None
                now = current.get(table, {}).get(analysis_id)
                if _plain(recorded) != now:
                    errors.append(
                        f"row {analysis_id!r} was rendered under {declared.label} {recorded!r}, and "
                        f"{config.base.path} now gives {now!r}; the render is stale, so render it again "
                        "before it is emitted, checked or published (#643)"
                    )
    return errors


__all__ = ["CONFIG_FLAGS", "invocation_configs", "stale_decisions"]
