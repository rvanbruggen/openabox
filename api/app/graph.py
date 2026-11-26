"""Relate store connection, schema, and result serialisation.

The graph is embedded. Relate runs inside this process, so there is no
database server to reach, no second container to run, and no bolt URI to
configure — the store is a directory on disk, opened at startup.

Two properties of an embedded Relate connection shape everything in this
module, and both were established by testing rather than assumption:

1. **A connection is thread-affine.** Used from any thread other than the one
   that opened it, it raises `ProgrammingError ... connections are
   thread-affine`.
2. **Only one connection may hold a store at a time**, even inside a single
   process. A second `relate.connect()` on the same path fails with
   `storage locked`.

Together those mean the store is owned by exactly one thread and every call
from the event loop hops onto it. `_executor` is that thread: a pool of one.
This serialises database access, which is the deliberate trade for dropping a
2 GB JVM — one user's queries do not contend, and the alternative (a pool of
connections) is not available at any price.

Because the process holds the only writer lease, the API must run as a single
process: no `uvicorn --reload` (its reloader and worker are two processes) and
no `--workers` above 1. The second one to start would get `storage locked`.
"""

import asyncio
import concurrent.futures
import logging
import os
import shutil
import tarfile
from datetime import date, datetime, time, timezone
# `Path` below is Relate's graph path type, so the filesystem one needs another
# name. Importing both as `Path` silently gives you whichever came last, which
# is exactly the sort of thing that only shows up at runtime.
from pathlib import Path as FsPath

import relate
from relate import Duration, Node, Path, Point, Relationship, Temporal

from . import config
from .version import __version__

logger = logging.getLogger(__name__)

# Constraints double as the uniqueness guarantee that makes MERGE-based
# ingestion idempotent, so re-ingesting a company never duplicates nodes.
SCHEMA_STATEMENTS = [
    "CREATE CONSTRAINT company_cbe IF NOT EXISTS "
    "FOR (c:Company) REQUIRE c.cbe_number IS UNIQUE",
    "CREATE CONSTRAINT establishment_number IF NOT EXISTS "
    "FOR (e:Establishment) REQUIRE e.establishment_number IS UNIQUE",
    "CREATE CONSTRAINT address_key IF NOT EXISTS "
    "FOR (a:Address) REQUIRE a.key IS UNIQUE",
    "CREATE CONSTRAINT city_key IF NOT EXISTS "
    "FOR (c:City) REQUIRE c.key IS UNIQUE",
    "CREATE CONSTRAINT nace_key IF NOT EXISTS "
    "FOR (n:NaceCode) REQUIRE n.key IS UNIQUE",
    "CREATE CONSTRAINT form_code IF NOT EXISTS "
    "FOR (f:JuridicalForm) REQUIRE f.code IS UNIQUE",
    "CREATE CONSTRAINT situation_code IF NOT EXISTS "
    "FOR (s:JuridicalSituation) REQUIRE s.code IS UNIQUE",
    # Person nodes come from NBB filings: natural-person shareholders and
    # directors. The key is constructed (see identity.py) because filings carry
    # no personal identifier.
    "CREATE CONSTRAINT person_key IF NOT EXISTS "
    "FOR (p:Person) REQUIRE p.key IS UNIQUE",
    # One node per annual-accounts filing, so every ownership edge can point
    # back at the document that claimed it.
    "CREATE CONSTRAINT deposit_id IF NOT EXISTS "
    "FOR (d:Deposit) REQUIRE d.id IS UNIQUE",
    # Foreign and unidentified parties cannot live in the CBE namespace, so they
    # get their own key. They carry the Company label too, which is what keeps
    # existing traversals working across the boundary.
    "CREATE CONSTRAINT external_entity_key IF NOT EXISTS "
    "FOR (e:ExternalEntity) REQUIRE e.key IS UNIQUE",
    "CREATE INDEX company_hydrated IF NOT EXISTS "
    "FOR (c:Company) ON (c._hydrated)",
    # Post code and city moved from Address to City; drop the index that
    # pointed at the property Address no longer carries.
    "DROP INDEX address_post_code IF EXISTS",
    "CREATE INDEX city_post_code IF NOT EXISTS FOR (c:City) ON (c.post_code)",
    "CREATE INDEX city_name IF NOT EXISTS FOR (c:City) ON (c.name)",
    "CREATE INDEX deposit_period_end IF NOT EXISTS "
    "FOR (d:Deposit) ON (d.period_end)",
    "CREATE INDEX person_last_name IF NOT EXISTS "
    "FOR (p:Person) ON (p.last_name)",
    # Lets name search be answered from cache instead of spending API quota.
    "CREATE FULLTEXT INDEX company_names IF NOT EXISTS "
    "FOR (c:Company) ON EACH [c.denomination, c.commercial_name, c.abbreviation]",
    # People come only from NBB filings, so they exist in the graph or nowhere —
    # there is no upstream endpoint to fall back to. Without this index a
    # shareholder or director could be looked at but never looked up.
    "CREATE FULLTEXT INDEX person_names IF NOT EXISTS "
    "FOR (p:Person) ON EACH [p.name, p.first_name, p.last_name]",
]

# Every counter Relate reports that means the statement changed something. Used
# to tell a reading query from a writing one — see run_console.
_WRITE_COUNTERS = (
    "nodes_created",
    "nodes_deleted",
    "relationships_created",
    "relationships_deleted",
    "properties_set",
    "labels_added",
    "labels_removed",
    "indexes_added",
    "indexes_removed",
    "constraints_added",
    "constraints_removed",
)

_executor: concurrent.futures.ThreadPoolExecutor | None = None
_conn: "relate.Connection | None" = None


class WriteRefused(RuntimeError):
    """A query submitted as read-only tried to change the graph."""


def _get_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _executor
    if _executor is None:
        # max_workers=1 is load-bearing, not a tuning choice: it is what
        # guarantees every statement runs on the one thread that owns the
        # connection.
        _executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="relate"
        )
    return _executor


def _connection() -> "relate.Connection":
    """The store handle. Only ever called on the executor's single thread."""
    global _conn
    if _conn is None:
        _conn = relate.connect(config.RELATE_DATABASE)
        logger.info("Opened Relate store at %s", config.RELATE_DATABASE)
    return _conn


async def _on_db_thread(fn):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_get_executor(), fn)


async def close_store() -> None:
    global _executor, _conn

    def _close():
        global _conn
        if _conn is not None:
            _conn.close()
            _conn = None

    if _executor is not None:
        await _on_db_thread(_close)
        _executor.shutdown(wait=True)
        _executor = None


def _apply_schema(conn) -> None:
    """Runs on the database thread. Also called after a restore, since a
    restored store may predate an index this version expects."""
    for statement in SCHEMA_STATEMENTS:
        conn.execute(statement)


async def init_schema() -> None:
    await _on_db_thread(lambda: _apply_schema(_connection()))
    logger.info("Applied %d schema statements", len(SCHEMA_STATEMENTS))


def _rows(cursor) -> list[dict]:
    return [to_jsonable(dict(record)) for record in cursor.fetchall()]


async def run_write(query: str, **params) -> list[dict]:
    def _work():
        return _rows(_connection().execute(query, params or None))

    return await _on_db_thread(_work)


async def run_read(query: str, **params) -> list[dict]:
    """Run one of this application's own queries.

    Reads and writes go through the same connection — embedded Relate has no
    separate read path — so this differs from `run_write` only in intent. For
    queries typed by a user, use `run_console`, which does enforce read-only.
    """
    def _work():
        return _rows(_connection().execute(query, params or None))

    return await _on_db_thread(_work)


async def run_write_tx(work, *args):
    """Run `work(tx, *args)` as one atomic transaction and commit it.

    `work` is synchronous and runs on the database thread; `tx.run(query,
    **params)` is its only entry point. Ingestion needs this because a company
    and its addresses, cities, forms and establishments are written by several
    statements that must land together or not at all.
    """
    def _work():
        conn = _connection()
        conn.autocommit = False
        try:
            result = work(_Tx(conn), *args)
            conn.commit()
            return result
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.autocommit = True

    return await _on_db_thread(_work)


class _Tx:
    """The handle passed to `run_write_tx` work functions."""

    __slots__ = ("_conn",)

    def __init__(self, conn):
        self._conn = conn

    def run(self, query: str, **params):
        return self._conn.execute(query, params or None)


async def run_console(query: str, **params) -> list[dict]:
    """Run a user-supplied query and guarantee it cannot change the graph.

    Read-only is enforced by the engine, not by pattern-matching the query
    text: the statement runs inside an explicit transaction that is always
    rolled back, so a write clause is discarded whatever it was. This was
    verified against `DETACH DELETE`, a bulk `SET`, and `DROP CONSTRAINT` /
    `DROP INDEX` / `CREATE INDEX` / `CREATE CONSTRAINT` — all contained.

    Relate reports what a statement touched, so a write is also *detected* and
    raises rather than silently returning rows it has just thrown away. Note
    that the write does execute before being rolled back, which is the one
    thing a server-side read transaction would have done better: a hostile
    statement costs the work of running it, then changes nothing.
    """
    def _work():
        conn = _connection()
        conn.autocommit = False
        try:
            cursor = conn.execute(query, params or None)
            rows = _rows(cursor)
            stats = cursor.stats or {}
        finally:
            conn.rollback()
            conn.autocommit = True

        changed = {k: v for k in _WRITE_COUNTERS if (v := stats.get(k))}
        if changed:
            summary = ", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in changed.items())
            raise WriteRefused(
                "This console is read-only. The query changed the graph "
                f"({summary}) and was rolled back — nothing was saved."
            )
        return rows

    return await _on_db_thread(_work)


# --------------------------------------------------------------------------
# Backup and restore
#
# Backups are native .rl bundles, produced by `relate clone`. Three reasons
# that is worth a 35 MB binary in the image rather than tarring the store
# directory:
#
# 1. A plain copy of a directory store is a complete backup only while no
#    process has it open — a copy cannot tell whether a commit is in flight.
#    This application holds the writer lease for as long as it runs, so a tar
#    taken from a live store has a window in which it captures a torn state.
#    `clone` is documented as consistent against a directory being written.
# 2. It needs no pause. Closing the store around a tar would also be correct,
#    but costs a few hundred milliseconds of downtime per backup.
# 3. A .rl is one file that any Relate tool opens directly — `relate query
#    --database backup.rl` — with nothing to unpack first.
#
# Restore still accepts the .tar.gz backups that versions 0.11.0 to 0.11.2
# produced, so an existing backup is not stranded by the change.
# --------------------------------------------------------------------------

# Overridable so the tests can point at a CLI that is not on PATH.
RELATE_CLI = os.environ.get("RELATE_CLI", "relate")

# Leading bytes that identify what someone uploaded. A .rl bundle's superblock
# magic, and gzip's.
RL_MAGIC = b"MDBCLB01"
GZIP_MAGIC = b"\x1f\x8b"


class BackupError(RuntimeError):
    """The store could not be copied."""


class RestoreError(RuntimeError):
    """An uploaded archive could not be made into a working store."""


def _store_path() -> FsPath:
    return FsPath(config.RELATE_DATABASE)


def _counts(conn) -> dict:
    row = conn.execute(
        "MATCH (n) WITH count(n) AS nodes "
        "OPTIONAL MATCH ()-[r]->() RETURN nodes, count(r) AS relationships"
    ).single()
    return dict(row) if row else {"nodes": 0, "relationships": 0}


async def _relate(*args: str) -> str:
    """Run the Relate CLI. Off the database thread — it reads the store
    directory itself and never touches our connection."""
    try:
        proc = await asyncio.create_subprocess_exec(
            RELATE_CLI, *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise BackupError(
            f"The Relate CLI ({RELATE_CLI}) is not installed in this image. "
            "Backup and restore need it; rebuild with `docker compose build`."
        ) from exc
    out, err = await proc.communicate()
    if proc.returncode != 0:
        # The CLI appends an advisory "hint:" line addressed to coding agents.
        # Taking the last line of stderr therefore reports the hint and throws
        # the actual error away, which is worse than useless when something
        # fails. Keep the real lines, in order.
        lines = [
            line.strip()
            for line in (err or out).decode(errors="replace").splitlines()
            if line.strip() and not line.strip().startswith("hint:")
        ]
        raise BackupError(lines[0] if lines else f"relate {args[0]} failed")
    return out.decode(errors="replace")


async def backup_to_file(dest: str) -> dict:
    """Clone the store into a .rl bundle at `dest`, which must not exist.

    No pause and no flush: clone reads the write-ahead log, so a commit made
    since the last checkpoint is in the backup.
    """
    store = _store_path()
    if not store.exists():
        raise BackupError("There is no store to back up yet.")
    await _relate("clone", str(store), dest)
    counts = await _on_db_thread(lambda: _counts(_connection()))
    return {**counts, "bytes": os.path.getsize(dest)}


def _looks_like_a_store(path: FsPath) -> bool:
    """Whether a directory holds a Relate store.

    `manifest.json` alone is not the test: it is written by a checkpoint, so a
    store that has never checkpointed — one tarred minutes after it was
    created — has only its write-ahead log and lock files. Either marker is
    enough, and a directory with neither is not a store.
    """
    return (path / "manifest.json").is_file() or (path / "wal").is_dir()


def _locate_store(extracted: FsPath) -> FsPath:
    """Find the store inside an extracted .tar.gz.

    Accepts an archive made by an earlier version (a `graph/` directory beside
    a manifest), one made by hand from the store directory under any name, and
    one whose members sit at the archive root.
    """
    if _looks_like_a_store(extracted):
        return extracted
    candidates = [
        d for d in sorted(extracted.iterdir())
        if d.is_dir() and _looks_like_a_store(d)
    ]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise RestoreError(
            "That archive does not contain a Relate store — nothing in it "
            "looks like one."
        )
    raise RestoreError(
        f"That archive contains {len(candidates)} stores; it should contain one."
    )


async def _materialise(src: str, candidate: FsPath, staging: FsPath) -> FsPath:
    """Turn whatever was uploaded into a directory store at `candidate`."""
    with open(src, "rb") as handle:
        head = handle.read(8)

    if head.startswith(RL_MAGIC):
        # `relate clone` picks the source layout from the path: a name ending
        # in .rl is a bundle, anything else is a directory. The upload landed
        # in a temporary file whose name says nothing, so give the CLI a path
        # that does. A link rather than a copy, since the bundle can be large;
        # a copy is the fallback where linking is refused.
        source = staging / "upload.rl"
        try:
            os.link(src, source)
        except OSError:
            shutil.copyfile(src, source)
        try:
            await _relate("clone", str(source), str(candidate))
        except BackupError as exc:
            raise RestoreError(f"That .rl bundle could not be opened: {exc}") from exc
        return candidate

    if head.startswith(GZIP_MAGIC):
        # A backup from 0.11.0–0.11.2, or one someone tarred by hand.
        unpacked = staging / "unpacked"
        try:
            with tarfile.open(src, "r:gz") as tar:
                # filter="data" refuses absolute paths, parent-directory
                # escapes and symlinks, so a hostile archive cannot write
                # outside the staging directory.
                tar.extractall(unpacked, filter="data")
        except tarfile.TarError as exc:
            raise RestoreError(f"Not a readable .tar.gz archive: {exc}") from exc
        return _locate_store(unpacked)

    raise RestoreError(
        "That file is neither a .rl bundle nor a .tar.gz archive."
    )


async def restore_from_file(src: str) -> dict:
    """Replace the live store with the one in the uploaded file.

    The order is the safety argument: the upload is turned into a directory
    store off to one side and *opened read-only to prove it works* before the
    running store is touched at all. Only then is the connection closed and the
    directory swapped. If the swap or the reopen fails, the previous store is
    moved back and reopened, so a bad upload cannot leave the app with no graph.
    """
    store = _store_path()
    staging = store.parent / f".restore-{os.getpid()}"
    candidate = staging / "candidate"
    previous = store.parent / f"{store.name}.replaced"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)

    try:
        candidate = await _materialise(src, candidate, staging)

        def _swap():
            global _conn
            try:
                probe = relate.connect(str(candidate), read_only=True)
            except Exception as exc:
                raise RestoreError(
                    f"The store in that file could not be opened: {exc}"
                ) from exc
            try:
                incoming = _counts(probe)
            finally:
                probe.close()

            if _conn is not None:
                _conn.close()
                _conn = None
            shutil.rmtree(previous, ignore_errors=True)
            swapped = False
            try:
                if store.exists():
                    os.rename(store, previous)
                shutil.move(str(candidate), str(store))
                swapped = True
                _conn = relate.connect(str(store))
                _apply_schema(_conn)
                restored = _counts(_conn)
            except Exception as exc:
                logger.exception("Restore failed after the swap; rolling back")
                try:
                    if _conn is not None:
                        _conn.close()
                        _conn = None
                    if swapped and store.exists():
                        shutil.rmtree(store, ignore_errors=True)
                    if previous.exists():
                        os.rename(previous, store)
                    _conn = relate.connect(str(store))
                except Exception:
                    logger.exception("Rollback failed; the store needs attention")
                    raise RestoreError(
                        "The restore failed and the previous graph could not be "
                        f"put back. The store it replaced is at {previous}; the "
                        "application needs a restart."
                    ) from exc
                raise RestoreError(f"Restore failed and was rolled back: {exc}") from exc

            logger.info(
                "Restored store: %s nodes, %s relationships",
                restored.get("nodes"),
                restored.get("relationships"),
            )
            return {**restored, "archive": incoming, "previous_store": str(previous)}

        return await _on_db_thread(_swap)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def collect_graph(rows) -> dict:
    """Extract a deduplicated {nodes, relationships} projection from results.

    Any query that returns nodes or relationships can be drawn on the canvas,
    including ad-hoc ones typed into the Cypher console — the projection is
    built by walking whatever came back rather than requiring a fixed shape.
    Relationships whose endpoints were not also returned are dropped, since
    there is nothing to attach them to.
    """
    nodes: dict[str, dict] = {}
    rels: dict[str, dict] = {}

    def walk(value):
        if isinstance(value, dict):
            kind = value.get("_type")
            if kind == "node":
                nodes[value["_id"]] = value
            elif kind == "relationship":
                rels[value["_id"]] = value
            elif kind == "path":
                for item in value.get("nodes", []):
                    walk(item)
                for item in value.get("relationships", []):
                    walk(item)
            else:
                for item in value.values():
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(rows)
    connected = [r for r in rels.values() if r["_start"] in nodes and r["_end"] in nodes]
    return {"nodes": list(nodes.values()), "relationships": connected}


def to_jsonable(value):
    """Convert Relate types into something FastAPI can serialise.

    Nodes and relationships keep their identity and labels so the frontend can
    render them on a graph canvas without a second lookup. `element_id` is the
    same string `elementId()` returns in Cypher, which is what lets
    /api/graph/expand send one back and have it resolve.

    Relate hands back stdlib `datetime` / `date` / `time` for most temporals,
    but not for all of them, and it has its own Duration and Point besides. The
    final branch is the important one: an unmapped type is stringified rather
    than passed through, because passing it through turns a serialisation gap
    into a 500 for the entire request.
    """
    if isinstance(value, Node):
        return {
            "_type": "node",
            "_id": value.element_id,
            "_labels": sorted(value.labels),
            **{k: to_jsonable(v) for k, v in value.items()},
        }
    if isinstance(value, Relationship):
        return {
            "_type": "relationship",
            "_id": value.element_id,
            "_rel_type": value.type,
            "_start": value.start_node_element_id,
            "_end": value.end_node_element_id,
            **{k: to_jsonable(v) for k, v in value.items()},
        }
    if isinstance(value, Path):
        return {
            "_type": "path",
            "nodes": [to_jsonable(n) for n in value.nodes],
            "relationships": [to_jsonable(r) for r in value.relationships],
        }
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    # Relate maps most temporals onto stdlib types, but not all of them: a
    # datetime carrying a named IANA zone comes back as its own Temporal,
    # which is not JSON-serialisable. `.text` is the lossless ISO-8601 form,
    # zone included.
    if isinstance(value, Temporal):
        return value.text
    if isinstance(value, Duration):
        return str(value)  # ISO-8601, e.g. "P2M1D"
    if isinstance(value, Point):
        point = {"srid": value.srid, "x": value.x, "y": value.y}
        if value.z is not None:
            point["z"] = value.z
        return point
    if isinstance(value, dict):
        return {k: to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    # Anything else is a database type this function has not been taught. It
    # used to be returned untouched, which meant an unknown type travelled all
    # the way to FastAPI's encoder and produced a 500 for the whole request —
    # a serialisation gap presenting as an outage. Degrading to a string keeps
    # the response intact and legible, and is a far better failure than
    # dropping the endpoint.
    logger.warning(
        "to_jsonable: no mapping for %s; coercing to string", type(value).__name__
    )
    return str(value)
