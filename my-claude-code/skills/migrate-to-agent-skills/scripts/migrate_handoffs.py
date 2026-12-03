# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Copy handoff notes from the my-claude-code data directory to the agent-skills handoff store.

Usage: uv run migrate_handoffs.py <source handoffs dir> <target handoffs dir> [--apply]

Both directories hold one subdirectory per project. Without --apply the script prints the plan and changes nothing.
Each note gets a name that the agent-skills `list_handoffs` tool accepts. Copies keep the modification time, which
sets the order of the list. A note already in the target with the same text is skipped. A note whose target name
holds different text is a conflict and is not copied. The source is never changed.
"""

import argparse
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import assert_never


class Outcome(StrEnum):
    copy = "copy"
    same = "same"
    conflict = "conflict"


@dataclass(frozen=True)
class SourceHandoff:
    project: str
    path: Path
    modified: datetime


@dataclass(frozen=True)
class HandoffMove:
    source: SourceHandoff
    target: Path
    outcome: Outcome


def get_target_name(stem: str, modified: datetime) -> str:
    """Keep the leading timestamp when the stem has one, else use the modification time. Fold the rest into a slug."""
    match re.fullmatch(r"(\d{8}T\d{6})-?(.*)", stem):
        case re.Match() as found:
            stamp, rest = found[1], found[2]
        case None:
            stamp, rest = modified.strftime("%Y%m%dT%H%M%S"), stem
        case _ as unreachable:
            assert_never(unreachable)
    slug = re.sub(r"[^a-z0-9]+", "-", rest.casefold()).strip("-") or "handoff"
    return f"{stamp}-{slug}"


def scan_source(root: Path) -> list[SourceHandoff]:
    return [
        SourceHandoff(
            project=path.parent.name,
            path=path,
            modified=datetime.fromtimestamp(path.stat().st_mtime),
        )
        for path in sorted(root.glob("*/*.md"))
        if path.is_file()
    ]


def plan_moves(handoffs: list[SourceHandoff], target_root: Path) -> list[HandoffMove]:
    """Two notes that fold into one target name are a conflict for every note after the first."""
    claimed: dict[Path, str] = {}
    moves: list[HandoffMove] = []
    for handoff in handoffs:
        target = target_root / handoff.project / f"{get_target_name(handoff.path.stem, handoff.modified)}.md"
        text = handoff.path.read_text(encoding="utf-8")
        if target in claimed:
            outcome = Outcome.same if claimed[target] == text else Outcome.conflict
        elif target.exists():
            outcome = Outcome.same if target.read_text(encoding="utf-8") == text else Outcome.conflict
        else:
            outcome = Outcome.copy
        claimed.setdefault(target, text)
        moves.append(HandoffMove(source=handoff, target=target, outcome=outcome))
    return moves


def apply_moves(moves: list[HandoffMove]) -> None:
    for move in moves:
        match move.outcome:
            case Outcome.copy:
                move.target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(move.source.path, move.target)
            case Outcome.same | Outcome.conflict:
                pass
            case _ as unreachable:
                assert_never(unreachable)


def report(moves: list[HandoffMove], applied: bool) -> None:
    for move in moves:
        print(f"{move.outcome:<8} {move.source.project}/{move.source.path.name} -> {move.target}")
    counts = {outcome: sum(move.outcome == outcome for move in moves) for outcome in Outcome}
    verb = "copied" if applied else "to copy"
    print(
        f"{counts[Outcome.copy]} {verb}, {counts[Outcome.same]} already present, {counts[Outcome.conflict]} conflicts"
    )


class Arguments(argparse.Namespace):
    source: Path
    target: Path
    apply: bool


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", type=Path, help="The old handoffs directory.")
    parser.add_argument("target", type=Path, help="The handoffs directory in the agent-skills data directory.")
    parser.add_argument("--apply", action="store_true", help="Copy the notes. Without it, print the plan only.")
    args = parser.parse_args(namespace=Arguments())
    if not args.source.is_dir():
        parser.error(f"no handoffs directory at {args.source}")
    moves = plan_moves(scan_source(args.source), args.target)
    if args.apply:
        apply_moves(moves)
    report(moves, args.apply)


if __name__ == "__main__":
    main()
