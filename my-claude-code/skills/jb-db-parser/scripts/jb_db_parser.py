# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Flatten JetBrains IDE database introspection metadata into a SQLite file for querying.

JetBrains IDEs (DataGrip, IntelliJ IDEA Ultimate, PyCharm Professional, ...) store what they
introspect from each data source as a flat "dbm" XML model: one element per database object,
linked to its parent by id. This script loads those models, the data source definitions, and
the stored source text of views and routines into SQLite.

Usage:
    uv run jb_db_parser.py build <PATH> [<PATH> ...] [--out FILE]
    uv run jb_db_parser.py query <DB> "<SQL>" [--json]
    uv run jb_db_parser.py schema <DB>
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class DataSource:
    key: str
    name: str | None = None
    uuid: str | None = None
    rdbms: str | None = None
    format_version: str | None = None
    driver: str | None = None
    jdbc_url: str | None = None
    definition_file: str | None = None
    model_file: str | None = None


@dataclass
class DbObject:
    id: str
    parent_id: str | None
    kind: str
    name: str | None
    props: dict[str, str] = field(default_factory=dict)


@dataclass
class SourceText:
    data_source: str
    path: str
    kind: str
    name: str
    text: str


def ddl() -> str:
    return """
CREATE TABLE data_sources (
    data_source TEXT PRIMARY KEY,  -- uuid when known, else the model file path
    name TEXT, uuid TEXT, rdbms TEXT, format_version TEXT,
    driver TEXT, jdbc_url TEXT, definition_file TEXT, model_file TEXT
);
CREATE TABLE objects (
    data_source TEXT NOT NULL,
    id TEXT NOT NULL,
    parent_id TEXT,
    kind TEXT NOT NULL,     -- XML element name: database, schema, table, view, column, key, ...
    name TEXT,
    database TEXT,          -- nearest ancestor of kind database
    schema TEXT,            -- nearest ancestor of kind schema
    path TEXT,              -- names from the top down, joined with '.'
    PRIMARY KEY (data_source, id)
);
CREATE INDEX objects_kind ON objects (kind, name);
CREATE INDEX objects_parent ON objects (data_source, parent_id);
CREATE TABLE props (
    data_source TEXT NOT NULL,
    object_id TEXT NOT NULL,
    key TEXT NOT NULL,      -- child element or attribute name: DataType, NotNull, ColNames, ...
    value TEXT,
    PRIMARY KEY (data_source, object_id, key)
);
CREATE TABLE sources (
    data_source TEXT NOT NULL,
    path TEXT NOT NULL,     -- relative to the data source's storage directory
    kind TEXT,              -- directory the file sits in: view, routine, trigger, ...
    name TEXT,
    text TEXT
);

CREATE VIEW v_relations AS
SELECT o.data_source, o.database, o.schema, o.name AS relation, o.kind, o.id,
       (SELECT value FROM props p WHERE p.data_source = o.data_source AND p.object_id = o.id
          AND p.key = 'Comment') AS comment
FROM objects o
WHERE o.kind IN ('table', 'view', 'mat-view', 'foreign-table');

CREATE VIEW v_columns AS
SELECT r.data_source, r.database, r.schema, r.relation, r.kind AS relation_kind,
       c.name AS column_name,
       CAST(MAX(CASE p.key WHEN 'Position' THEN p.value END) AS INTEGER) AS position,
       MAX(CASE p.key WHEN 'DataType' THEN
           CASE WHEN instr(p.value, '|') > 0 THEN substr(p.value, 1, instr(p.value, '|') - 1)
                ELSE p.value END END) AS data_type,
       COALESCE(MAX(CASE p.key WHEN 'NotNull' THEN p.value END), '0') = '1' AS not_null,
       MAX(CASE p.key WHEN 'DefaultExpression' THEN p.value END) AS default_expression,
       MAX(CASE p.key WHEN 'Comment' THEN p.value END) AS comment
FROM v_relations r
JOIN objects c ON c.data_source = r.data_source AND c.parent_id = r.id AND c.kind = 'column'
LEFT JOIN props p ON p.data_source = c.data_source AND p.object_id = c.id
GROUP BY c.data_source, c.id;

CREATE VIEW v_constraints AS
SELECT r.data_source, r.database, r.schema, r.relation, k.kind, k.name AS constraint_name,
       replace(MAX(CASE p.key WHEN 'ColNames' THEN p.value END), char(10), ', ') AS columns,
       COALESCE(MAX(CASE p.key WHEN 'Primary' THEN p.value END), '0') = '1' AS is_primary,
       k.kind = 'key' OR COALESCE(MAX(CASE p.key WHEN 'Unique' THEN p.value END), '0') = '1' AS is_unique,
       MAX(CASE p.key WHEN 'RefSchemaName' THEN p.value END) AS ref_schema,
       MAX(CASE p.key WHEN 'RefTableName' THEN p.value END) AS ref_relation,
       replace(MAX(CASE p.key WHEN 'RefColNames' THEN p.value END), char(10), ', ') AS ref_columns,
       MAX(CASE p.key WHEN 'Predicate' THEN p.value END) AS predicate
FROM v_relations r
JOIN objects k ON k.data_source = r.data_source AND k.parent_id = r.id
     AND k.kind IN ('key', 'foreign-key', 'index', 'check')
LEFT JOIN props p ON p.data_source = k.data_source AND p.object_id = k.id
GROUP BY k.data_source, k.id;

CREATE VIEW v_foreign_keys AS
SELECT data_source, database, schema, relation, constraint_name, columns,
       COALESCE(ref_schema, schema) AS ref_schema, ref_relation, ref_columns
FROM v_constraints WHERE kind = 'foreign-key';
"""


def local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def is_uuid(text: str) -> bool:
    return re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", text) is not None


def sniff(path: Path, marker: bytes) -> bool:
    try:
        with path.open("rb") as handle:
            return marker in handle.read(8192)
    except OSError:
        return False


def discover(roots: list[Path]) -> tuple[list[Path], list[Path], list[Path]]:
    """Return (definition files, model files, storage directories) found under the roots."""
    files = [
        found
        for root in roots
        for found in ([root] if root.is_file() else root.rglob("*.xml"))
        if ".corrupted." not in found.name
    ]
    definitions = [f for f in files if f.name in ("dataSources.xml", "dataSources.local.xml")]
    models = [f for f in files if f not in definitions and sniff(f, b"database-model")]
    storages = [d for root in roots if root.is_dir() for d in root.rglob("storage_v2") if d.is_dir()]
    return definitions, models, storages


def read_definitions(paths: list[Path]) -> dict[str, DataSource]:
    sources: dict[str, DataSource] = {}
    for path in paths:
        try:
            tree = ET.parse(path)
        except ET.ParseError as error:
            print(f"skip {path}: {error}", file=sys.stderr)
            continue
        for element in tree.iter("data-source"):
            uuid = element.get("uuid")
            if not uuid:
                continue
            source = sources.setdefault(uuid, DataSource(key=uuid, uuid=uuid))
            source.name = element.get("name") or source.name
            source.driver = element.findtext("driver-ref") or source.driver
            source.jdbc_url = element.findtext("jdbc-url") or source.jdbc_url
            if path.name == "dataSources.xml":
                source.definition_file = str(path)
    return sources


def walk_model(model: ET.Element) -> Iterator[DbObject]:
    """Yield every object in a database-model element.

    An object is an element with an id attribute. Childless elements under it are its
    properties. The parent attribute links an object to its parent, and nesting is the
    fallback when it is absent.
    """
    synthetic = 0

    def visit(element: ET.Element, enclosing: str | None) -> Iterator[DbObject]:
        nonlocal synthetic
        for child in element:
            match child.get("id"), child.get("name"), len(child):
                case None, None, 0:
                    continue  # a property: read by its owner
                case None, _, _:
                    synthetic += 1
                    object_id = f"_{synthetic}"
                case found_id, _, _:
                    object_id = found_id
            props = {
                key: value
                for key, value in child.attrib.items()
                if key not in ("id", "parent", "name")
            } | {
                local_tag(prop.tag): (prop.text or "")
                for prop in child
                if prop.get("id") is None and prop.get("name") is None and len(prop) == 0
            }
            yield DbObject(
                id=object_id,
                parent_id=child.get("parent") or enclosing,
                kind=local_tag(child.tag),
                name=child.get("name"),
                props=props,
            )
            yield from visit(child, object_id)

    yield from visit(model, None)


def read_model(path: Path, sources: dict[str, DataSource]) -> Iterator[tuple[DataSource, list[DbObject]]]:
    try:
        tree = ET.parse(path)
    except ET.ParseError as error:
        print(f"skip {path}: {error}", file=sys.stderr)
        return
    root = tree.getroot()
    stem = path.stem
    wrappers = [root] if local_tag(root.tag) == "dataSource" else list(root.iter("dataSource")) or [root]
    for wrapper in wrappers:
        models = [wrapper] if local_tag(wrapper.tag) == "database-model" else list(wrapper.iter("database-model"))
        for model in models:
            key = stem if is_uuid(stem) else str(path)
            source = sources.setdefault(key, DataSource(key=key, uuid=stem if is_uuid(stem) else None))
            source.name = source.name or wrapper.get("name")
            source.rdbms = model.get("dbms") or model.get("rdbms") or source.rdbms
            source.format_version = model.get("format-version")
            source.model_file = str(path)
            yield source, list(walk_model(model))


def read_storage(storage: Path, sources: dict[str, DataSource]) -> Iterator[SourceText]:
    owner = storage.parent.name
    key = owner if is_uuid(owner) else str(storage.parent)
    sources.setdefault(key, DataSource(key=key, uuid=owner if is_uuid(owner) else None))
    for file in storage.rglob("*"):
        if not file.is_file() or file.suffix == ".meta":
            continue
        meta = file.with_suffix(".meta")
        meta_name = next(
            (
                line[3:].strip()
                for line in (meta.read_text(errors="replace").splitlines() if meta.is_file() else [])
                if line.startswith("#n:")
            ),
            None,
        )
        # File stems look like "<name>.<hash>": drop the hash when no .meta names the object.
        name = meta_name or (file.stem.rsplit(".", 1)[0] if "." in file.stem else file.stem)
        yield SourceText(
            data_source=key,
            path=str(file.relative_to(storage)),
            kind=file.parent.name,
            name=name,
            text=file.read_text(errors="replace"),
        )


def resolve_paths(objects: list[DbObject]) -> list[tuple[DbObject, str | None, str | None, str]]:
    by_id = {obj.id: obj for obj in objects}

    def ancestry(obj: DbObject) -> list[DbObject]:
        chain: list[DbObject] = []
        seen: set[str] = set()
        current: DbObject | None = obj
        while current is not None and current.id not in seen:
            seen.add(current.id)
            chain.append(current)
            current = by_id.get(current.parent_id) if current.parent_id else None
        return chain[::-1]

    def nearest(chain: list[DbObject], kind: str) -> str | None:
        return next((item.name for item in reversed(chain) if item.kind == kind), None)

    return [
        (obj, nearest(chain, "database"), nearest(chain, "schema"), ".".join(i.name for i in chain if i.name))
        for obj in objects
        for chain in [ancestry(obj)]
    ]


def build(roots: list[Path], out: Path) -> None:
    missing = [str(root) for root in roots if not root.exists()]
    if missing:
        sys.exit(f"not found: {', '.join(missing)}")
    definitions, models, storages = discover(roots)
    sources = read_definitions(definitions)
    loaded = [pair for path in models for pair in read_model(path, sources)]
    texts = [text for storage in storages for text in read_storage(storage, sources)]

    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    with sqlite3.connect(out) as db:
        db.executescript(ddl())
        db.executemany(
            "INSERT INTO data_sources VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (s.key, s.name, s.uuid, s.rdbms, s.format_version, s.driver, s.jdbc_url, s.definition_file, s.model_file)
                for s in sources.values()
            ],
        )
        for source, objects in loaded:
            resolved = resolve_paths(objects)
            db.executemany(
                "INSERT OR REPLACE INTO objects VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [(source.key, o.id, o.parent_id, o.kind, o.name, d, s, p) for o, d, s, p in resolved],
            )
            db.executemany(
                "INSERT OR REPLACE INTO props VALUES (?, ?, ?, ?)",
                [(source.key, o.id, key, value) for o in objects for key, value in o.props.items()],
            )
        db.executemany(
            "INSERT INTO sources VALUES (?, ?, ?, ?, ?)",
            [(t.data_source, t.path, t.kind, t.name, t.text) for t in texts],
        )
        counts = dict(db.execute("SELECT kind, count(*) FROM objects GROUP BY kind ORDER BY count(*) DESC"))

    print(f"wrote {out}")
    print(f"data sources: {len(sources)}  model files: {len(models)}  source texts: {len(texts)}")
    for source in sources.values():
        print(f"  {source.key}  {source.name or '?'}  {source.rdbms or '-'}  {source.model_file or 'no model'}")
    print("objects: " + ", ".join(f"{kind} {n}" for kind, n in counts.items()))


def query(db_path: Path, sql: str, as_json: bool) -> None:
    if not db_path.is_file():
        sys.exit(f"not found: {db_path}")
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as db:
        try:
            cursor = db.execute(sql)
        except sqlite3.Error as error:
            sys.exit(f"sql error: {error}")
        headers = [column[0] for column in cursor.description or []]
        rows = cursor.fetchall()
    match as_json:
        case True:
            print(json.dumps([dict(zip(headers, row)) for row in rows], indent=1, default=str))
        case False:
            print("\t".join(headers))
            for row in rows:
                print("\t".join("" if value is None else str(value).replace("\n", "\\n") for value in row))


def schema(db_path: Path) -> None:
    if not db_path.is_file():
        sys.exit(f"not found: {db_path}")
    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as db:
        for (sql,) in db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND type IN ('table', 'view')"):
            print(sql + ";\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    build_cmd = commands.add_parser("build", help="parse metadata into a SQLite file")
    build_cmd.add_argument("paths", nargs="+", type=Path, help=".idea directories, IDE config directories, or model files")
    build_cmd.add_argument("--out", type=Path, default=Path(".claude/jb-db/metadata.sqlite"))

    query_cmd = commands.add_parser("query", help="run read-only SQL against a built file")
    query_cmd.add_argument("db", type=Path)
    query_cmd.add_argument("sql")
    query_cmd.add_argument("--json", action="store_true")

    schema_cmd = commands.add_parser("schema", help="print the tables and views of a built file")
    schema_cmd.add_argument("db", type=Path)

    args = parser.parse_args()
    match args.command:
        case "build":
            build([path.expanduser() for path in args.paths], args.out.expanduser())
        case "query":
            query(args.db.expanduser(), args.sql, args.json)
        case "schema":
            schema(args.db.expanduser())


if __name__ == "__main__":
    main()
