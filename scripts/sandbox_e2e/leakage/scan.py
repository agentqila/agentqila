"""Scan every durable destination for canaries: the database (generic, every text-like column of every table), files
under a directory tree, and raw payloads (fake OTLP collector, fake webhook receiver, export responses).

Generic by construction: the database scan lists columns from information_schema, so a table added later is scanned
with no change here; the file scan walks a whole tree (the sandbox run dir: HOME with the outbox, checkpoints,
debug-checkpoints, the decision samples, the debug log, plus proxy and dashboard logs)."""
from __future__ import annotations

import dataclasses
import gzip
import os
import zlib
from pathlib import Path

from .canary import Matcher

#: information_schema data types that can hold text (arrays and user-defined types are cast to text).
TEXT_TYPES = frozenset({"text", "character varying", "character", "json", "jsonb", "bytea", "xml", "ARRAY",
                        "USER-DEFINED", "tsvector", "name"})
SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")
MAX_FILE_BYTES = 64 * 1024 * 1024


@dataclasses.dataclass
class Found:
    """One canary hit at one location. `where` is table.column or a file path (relative to the scanned root)."""
    kind: str       # db | file | payload
    where: str
    row_id: str
    cid: str
    path: str
    cls: str
    variant: str
    offset: int = 0

    def safe(self) -> dict:
        return dataclasses.asdict(self)


def _expand(data: bytes):
    """The bytes plus any gzip / zlib-decompressed form (OTLP bodies and rotated logs may be compressed)."""
    yield data
    if data[:2] == b"\x1f\x8b":
        try:
            yield gzip.decompress(data)
        except Exception:
            pass
    elif data[:1] == b"\x78":
        try:
            yield zlib.decompress(data)
        except Exception:
            pass


def scan_bytes(matcher: Matcher, data, kind: str, where: str, row_id: str = "") -> list:
    out, seen = [], set()
    if data is None:
        return out
    if isinstance(data, memoryview):
        data = bytes(data)
    if isinstance(data, str):
        data = data.encode("utf-8", "surrogatepass")
    for blob in _expand(data):
        for h in matcher.scan(blob):
            if h.key() in seen:
                continue
            seen.add(h.key())
            out.append(Found(kind, where, row_id, h.cid, h.path, h.cls, h.variant, h.offset))
    return out


def text_columns(conn) -> dict:
    """{(schema, table): [(column, data_type)]} for every base table outside the system schemas."""
    rows = conn.execute(
        """SELECT c.table_schema, c.table_name, c.column_name, c.data_type
           FROM information_schema.columns c
           JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name
           WHERE t.table_type = 'BASE TABLE' AND c.table_schema NOT IN %s
           ORDER BY c.table_schema, c.table_name, c.ordinal_position""" % (str(SYSTEM_SCHEMAS),)).fetchall()
    out: dict = {}
    for schema, table, col, dtype in rows:
        if schema.startswith("pg_temp") or schema.startswith("pg_toast"):
            continue
        out.setdefault((schema, table), [])
        if dtype in TEXT_TYPES:
            out[(schema, table)].append((col, dtype))
    return out


def _pk(conn, schema: str, table: str) -> list:
    rows = conn.execute(
        """SELECT a.attname FROM pg_index i
           JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
           WHERE i.indrelid = (quote_ident(%s) || '.' || quote_ident(%s))::regclass AND i.indisprimary
           ORDER BY a.attnum""", (schema, table)).fetchall()
    return [r[0] for r in rows]


def scan_db(conn, matcher: Matcher) -> tuple:
    """(found, tables) : every hit in every text-like column of every table, and {table: [columns]} scanned.
    A table outside `public` is reported as schema.table."""
    from psycopg import sql
    found, scanned, rows_in = [], {}, {}
    scan_db.row_counts = rows_in
    for (schema, table), cols in text_columns(conn).items():
        name = table if schema == "public" else f"{schema}.{table}"
        scanned[name] = [c for c, _t in cols]
        if not cols:
            continue
        try:
            rows_in[name] = conn.execute(sql.SQL("SELECT count(*) FROM {}.{}").format(
                sql.Identifier(schema), sql.Identifier(table))).fetchone()[0]
        except Exception:
            conn.rollback()
        pk = _pk(conn, schema, table)
        id_expr = (sql.SQL(" || ',' || ").join(sql.SQL("COALESCE({}::text, '')").format(sql.Identifier(k))
                                                for k in pk) if pk else sql.SQL("ctid::text"))
        sel = [sql.SQL("{} AS {}").format(sql.Identifier(c) if t == "bytea" else
                                          sql.SQL("{}::text").format(sql.Identifier(c)),
                                          sql.Identifier(f"c{i}")) for i, (c, t) in enumerate(cols)]
        # a table with a source_type column (cc_content) tags each location with it, so captured commands and plan
        # text (source_type tool_command / plan_text) are told apart from the request / response pair
        tagged = any(c == "source_type" for c, _t in cols)
        if tagged:
            sel.append(sql.SQL("{}::text AS cc_source_type").format(sql.Identifier("source_type")))
        q = sql.SQL("SELECT {} AS cc_row_id, {} FROM {}.{}").format(
            id_expr, sql.SQL(", ").join(sel), sql.Identifier(schema), sql.Identifier(table))
        try:
            with conn.cursor() as cur:
                cur.execute(q)
                for row in cur:
                    rid = row[0]
                    tag = f"#{row[-1]}" if tagged and row[-1] else ""
                    for (c, _t), v in zip(cols, row[1:1 + len(cols)]):
                        if v is None:
                            continue
                        found += scan_bytes(matcher, v, "db", f"{name}.{c}{tag}", str(rid))
        except Exception as e:  # a table we cannot read is reported, never skipped silently
            conn.rollback()
            found.append(Found("db", f"{name}.*", "", "scan_error", "", "", type(e).__name__))
    return found, scanned


def scan_tree(root: Path, matcher: Matcher, skip=()) -> tuple:
    """(found, files) for every regular file under root (relative paths, forward slashes)."""
    root = Path(root)
    found, files = [], []
    if not root.exists():
        return found, files
    for dirpath, _dirs, names in os.walk(root):
        for n in names:
            p = Path(dirpath) / n
            rel = p.relative_to(root).as_posix()
            if any(rel == s or rel.startswith(s + "/") for s in skip):
                continue
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                with open(p, "rb") as fh:
                    data = fh.read(MAX_FILE_BYTES)
            except OSError:
                continue
            files.append(rel)
            found += scan_bytes(matcher, data, "file", rel)
    return found, files


def temp_snapshot(temp: Path) -> dict:
    """{path: mtime} of the files directly in a temp dir and one level below (the tempfile.gettempdir() diff)."""
    out = {}
    try:
        for e in os.scandir(temp):
            try:
                if e.is_file(follow_symlinks=False):
                    out[e.path] = e.stat().st_mtime
                elif e.is_dir(follow_symlinks=False):
                    for f in os.scandir(e.path):
                        if f.is_file(follow_symlinks=False):
                            out[f.path] = f.stat().st_mtime
            except OSError:
                continue
    except OSError:
        pass
    return out


def scan_temp_diff(before: dict, after: dict, matcher: Matcher, exclude_prefix: str, cap=4 * 1024 * 1024) -> tuple:
    """Hits in temp files that are new or changed since `before` (outside our own run dir, smaller than `cap`)."""
    found, files = [], []
    for path, mt in after.items():
        if path.lower().startswith(exclude_prefix.lower()):
            continue
        if before.get(path) == mt:
            continue
        try:
            if os.path.getsize(path) > cap:
                continue
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        files.append(path)
        found += scan_bytes(matcher, data, "file", path)
    return found, files
