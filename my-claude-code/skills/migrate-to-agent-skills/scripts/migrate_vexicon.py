# /// script
# requires-python = ">=3.12"
# dependencies = ["vexicon==0.7.2"]
# ///
"""Move the vexicon plugin's knowledge store into the agent-skills store.

Usage: uv run migrate_vexicon.py <source dir> <target dir> [--device auto|cpu|cuda] [--apply]

The source dir holds `chroma/` and `hybrid.db`: the old vexicon plugin's data directory. The target dir is the
`vexicon` directory in the agent-skills data directory. No process may hold either store open. Without --apply the
script prints the plan and changes nothing.

When the target has no `chroma/`, the store files are copied as they are. Otherwise each entry is added to the space
of the same name in the target, which embeds it again with that space's model. A space that the target lacks is
created with the source space's readme, model and metadata. An entry whose ID is in the target with the same text is
skipped. An entry whose ID is in the target with different text is a conflict and is not added. The source is read
from a temporary copy, so it is never changed.
"""

import argparse
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never

from vexicon import Device, Entry, HybridClient, Metadata, NewEntry, SpaceInfo


@dataclass(frozen=True)
class SpaceMove:
    """What one source space brings to the target. Each source entry is in exactly one of the four lists."""

    space: SpaceInfo
    create: bool
    additions: list[NewEntry]
    present: list[str]
    conflicts: list[str]
    textless: list[str]


def copy_store(source: Path, target: Path) -> None:
    """Copies `chroma/` and every `hybrid.db` file, the SQLite write-ahead log included."""
    target.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source / "chroma", target / "chroma")
    for path in source.glob("hybrid.db*"):
        shutil.copy2(path, target / path.name)


def to_new_entry(entry_id: str, text: str, metadata: Metadata | None) -> NewEntry:
    """Keeps the stored creation time, which vexicon holds in the metadata."""
    meta = {key: value for key, value in (metadata or {}).items() if key != "created_at"} or None
    match (metadata or {}).get("created_at"):
        case int() | float() as created_at:
            return NewEntry(id=entry_id, text=text, meta=meta, created_at=int(created_at))
        case _:
            return NewEntry(id=entry_id, text=text, meta=meta)


def plan_space(space: SpaceInfo, create: bool, source: list[Entry], target: list[Entry]) -> SpaceMove:
    texts = {entry.id: entry.text for entry in target}
    move = SpaceMove(space=space, create=create, additions=[], present=[], conflicts=[], textless=[])
    for entry in source:
        match entry.text:
            case None:
                move.textless.append(entry.id)
            case str() as text if entry.id not in texts:
                move.additions.append(to_new_entry(entry.id, text, entry.metadata_raw))
            case str() as text if texts[entry.id] == text:
                move.present.append(entry.id)
            case str():
                move.conflicts.append(entry.id)
            case _ as unreachable:
                assert_never(unreachable)
    return move


def plan_spaces(source: HybridClient, target: HybridClient) -> list[SpaceMove]:
    present = {space.name for space in target.list_spaces()}
    moves: list[SpaceMove] = []
    for summary in source.list_spaces():
        entries = source.list_entries(summary.name)
        create = summary.name not in present
        existing = [] if create else target.list_entries(summary.name, ids=[entry.id for entry in entries])
        moves.append(plan_space(source.get_space(summary.name), create, entries, existing))
    return moves


def apply_spaces(moves: list[SpaceMove], target: HybridClient) -> None:
    for move in moves:
        if move.create:
            target.create_space(
                move.space.name,
                readme=move.space.readme,
                embedding_repo_id=move.space.embedding_repo_id,
                metadata=move.space.metadata,
            )
        if move.additions:
            target.add_entries(move.space.name, move.additions)


def report_spaces(moves: list[SpaceMove], applied: bool) -> None:
    for move in moves:
        action = "create" if move.create else "merge"
        verb = "added" if applied else "to add"
        counts = [
            f"{len(move.additions)} {verb}",
            f"{len(move.present)} already present",
            f"{len(move.conflicts)} conflicts",
            f"{len(move.textless)} without text",
        ]
        print(f"{action} {move.space.name} ({move.space.embedding_repo_id}): {', '.join(counts)}")
        for entry_id in move.conflicts:
            print(f"  conflict {entry_id}")
        for entry_id in move.textless:
            print(f"  without text {entry_id}")


def merge_stores(source: Path, target: Path, device: Device, apply: bool) -> None:
    with tempfile.TemporaryDirectory() as scratch:
        snapshot = Path(scratch)
        copy_store(source, snapshot)
        with (
            HybridClient(snapshot / "chroma", snapshot / "hybrid.db", device=device) as source_client,
            HybridClient(target / "chroma", target / "hybrid.db", device=device) as target_client,
        ):
            moves = plan_spaces(source_client, target_client)
            if apply:
                apply_spaces(moves, target_client)
            report_spaces(moves, apply)


class Arguments(argparse.Namespace):
    source: Path
    target: Path
    device: Device
    apply: bool


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", type=Path, help="The old vexicon plugin data directory.")
    parser.add_argument("target", type=Path, help="The vexicon directory in the agent-skills data directory.")
    parser.add_argument("--device", type=Device, default=Device.auto, choices=list(Device))
    parser.add_argument("--apply", action="store_true", help="Write to the target. Without it, print the plan only.")
    args = parser.parse_args(namespace=Arguments())
    if not (args.source / "chroma").is_dir():
        parser.error(f"no vexicon store at {args.source}")
    if (args.target / "chroma").exists():
        merge_stores(args.source, args.target, args.device, args.apply)
    elif args.apply:
        copy_store(args.source, args.target)
        print(f"copied the store from {args.source} to {args.target}")
    else:
        print(f"copy the store from {args.source} to {args.target}")


if __name__ == "__main__":
    main()
