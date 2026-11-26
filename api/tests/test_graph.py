"""Embedded-store tests: schema, serialisation, atomicity, console safety.

The store moved from a Neo4j server to an in-process Relate store, which moved
three guarantees out of the database and into this repository. Each one is
pinned here:

**Read-only.** The Cypher console used to be safe because the server refused
writes in a read transaction. Relate embedded has no such mode, so
`graph.run_console` runs the statement in a transaction it always rolls back.
That is only a guarantee if it holds for schema statements too — a console that
cannot delete a node but can drop a uniqueness constraint would quietly break
ingestion idempotency instead. So `DROP CONSTRAINT` and friends are tested
alongside `DETACH DELETE`.

**Atomicity.** Ingestion writes a company and its addresses, cities, forms and
establishments with several statements that must land together. That used to be
`session.execute_write`; it is now `graph.run_write_tx`, and a failure halfway
through must leave nothing behind.

**Identity.** The graph canvas round-trips `elementId()` strings through
/api/graph/expand. If Relate's `Node.element_id` and its Cypher `elementId()`
ever disagreed, expanding a node would silently find nothing.
"""

import asyncio
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import config, graph  # noqa: E402


def _fresh_store():
    """Point the module at an empty store and reset its lazily-held handle."""
    asyncio.run(graph.close_store())
    tmp = tempfile.mkdtemp(prefix="openabox-test-")
    config.RELATE_DATABASE = str(Path(tmp) / "graph")
    return tmp


def _run(coro):
    return asyncio.run(coro)


COMPANY = """
MERGE (c:Company {cbe_number: $cbe})
SET c.denomination = $name, c._fetched_at = datetime(), c._hydrated = true
MERGE (a:Address {key: $addr})
MERGE (c)-[:REGISTERED_AT]->(a)
"""


def _seed():
    _run(graph.init_schema())
    _run(graph.run_write(COMPANY, cbe="0400378485", name="Colruyt Group",
                         addr="edingensesteenweg|196"))


def test_schema_applies_and_is_idempotent():
    """Every statement in SCHEMA_STATEMENTS must run on a fresh and a warm store."""
    tmp = _fresh_store()
    try:
        _run(graph.init_schema())
        _run(graph.init_schema())  # a restart re-runs them; IF NOT EXISTS must hold
        names = {r["name"] for r in _run(graph.run_read(
            "SHOW CONSTRAINTS YIELD name RETURN name"))}
        assert "company_cbe" in names, names
        assert "person_key" in names, names
        indexes = {r["name"] for r in _run(graph.run_read(
            "SHOW INDEXES YIELD name RETURN name"))}
        assert "company_names" in indexes, indexes
        assert "person_names" in indexes, indexes
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_merge_ingestion_is_idempotent():
    """Re-ingesting a company must not duplicate it — this is what the
    uniqueness constraints are for."""
    tmp = _fresh_store()
    try:
        _seed()
        _run(graph.run_write(COMPANY, cbe="0400378485", name="Colruyt Group",
                             addr="edingensesteenweg|196"))
        rows = _run(graph.run_read(
            "MATCH (c:Company) RETURN count(c) AS companies"))
        assert rows[0]["companies"] == 1, rows
        rels = _run(graph.run_read(
            "MATCH ()-[r:REGISTERED_AT]->() RETURN count(r) AS n"))
        assert rels[0]["n"] == 1, rels
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_fulltext_index_answers_name_search():
    """Name search is served from the cache via this index, not from API quota."""
    tmp = _fresh_store()
    try:
        _seed()
        rows = _run(graph.run_read(
            "MATCH (c:Company) "
            "SEARCH c IN (FULLTEXT INDEX company_names FOR $term LIMIT 25) "
            "SCORE AS score RETURN c AS company, score", term="Colruyt"))
        assert len(rows) == 1, rows
        assert rows[0]["company"]["denomination"] == "Colruyt Group"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_to_jsonable_shapes_nodes_rels_and_paths():
    tmp = _fresh_store()
    try:
        _seed()
        rows = _run(graph.run_read(
            "MATCH p=(c:Company)-[r:REGISTERED_AT]->(a:Address) RETURN c, r, a, p"))
        node, rel, path = rows[0]["c"], rows[0]["r"], rows[0]["p"]

        assert node["_type"] == "node"
        assert node["_labels"] == ["Company"]
        assert node["cbe_number"] == "0400378485"
        # datetime() must arrive as an ISO string, not an unserialisable object
        assert isinstance(node["_fetched_at"], str), node["_fetched_at"]
        assert "T" in node["_fetched_at"]

        assert rel["_type"] == "relationship"
        assert rel["_rel_type"] == "REGISTERED_AT"
        assert rel["_start"] == node["_id"]
        assert rel["_end"] == rows[0]["a"]["_id"]

        assert path["_type"] == "path"
        assert len(path["nodes"]) == 2
        assert len(path["relationships"]) == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_element_id_round_trips_through_cypher():
    """What /api/graph/expand does: send an element id back and re-find the node."""
    tmp = _fresh_store()
    try:
        _seed()
        rows = _run(graph.run_read("MATCH (c:Company) RETURN c, elementId(c) AS id"))
        assert rows[0]["id"] == rows[0]["c"]["_id"], rows[0]
        again = _run(graph.run_read(
            "MATCH (n) WHERE elementId(n) = $id RETURN n.cbe_number AS cbe",
            id=rows[0]["id"]))
        assert again[0]["cbe"] == "0400378485", again
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_collect_graph_drops_dangling_relationships():
    """A relationship whose endpoints were not returned has nothing to attach to."""
    rows = [{
        "r": {"_type": "relationship", "_id": "r1", "_rel_type": "X",
              "_start": "n1", "_end": "n404"},
        "n": {"_type": "node", "_id": "n1", "_labels": ["Company"]},
    }]
    out = graph.collect_graph(rows)
    assert [n["_id"] for n in out["nodes"]] == ["n1"]
    assert out["relationships"] == []


def test_write_tx_is_atomic():
    """A failure partway through ingestion must leave nothing behind."""
    tmp = _fresh_store()
    try:
        _run(graph.init_schema())

        def work(tx, _):
            tx.run("MERGE (c:Company {cbe_number: '0111111111'})")
            tx.run("MERGE (a:Address {key: 'half|written'})")
            tx.run("THIS IS NOT CYPHER")  # boom

        try:
            _run(graph.run_write_tx(work, None))
            raise AssertionError("the bad statement should have raised")
        except AssertionError:
            raise
        except Exception:
            pass

        rows = _run(graph.run_read("MATCH (n) RETURN count(n) AS n"))
        assert rows[0]["n"] == 0, f"transaction leaked {rows[0]['n']} nodes"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_write_tx_commits_on_success():
    tmp = _fresh_store()
    try:
        _run(graph.init_schema())

        def work(tx, name):
            tx.run("MERGE (c:Company {cbe_number: '0222222222'}) SET c.denomination = $n",
                   n=name)
            tx.run("MERGE (a:Address {key: 'somewhere|1'})")
            return "done"

        assert _run(graph.run_write_tx(work, "Test NV")) == "done"
        rows = _run(graph.run_read(
            "MATCH (c:Company {cbe_number:'0222222222'}) RETURN c.denomination AS d"))
        assert rows[0]["d"] == "Test NV", rows
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# Every shape a hostile or careless console query could take. The schema ones
# matter as much as the data ones: dropping company_cbe would not visibly break
# anything until the next ingest silently duplicated a company.
CONSOLE_WRITES = [
    "CREATE (:Sneak)",
    "MATCH (c:Company) DETACH DELETE c",
    "MATCH (c:Company) SET c.denomination = 'wiped'",
    "MATCH ()-[r:REGISTERED_AT]->() DELETE r",
    "DROP CONSTRAINT company_cbe IF EXISTS",
    "DROP INDEX company_names IF EXISTS",
    "CREATE INDEX evil IF NOT EXISTS FOR (c:Company) ON (c.denomination)",
    "CREATE CONSTRAINT evil2 IF NOT EXISTS FOR (x:X) REQUIRE x.k IS UNIQUE",
]


def test_console_refuses_and_contains_every_write():
    tmp = _fresh_store()
    try:
        _seed()
        before_nodes = _run(graph.run_read("MATCH (n) RETURN count(n) AS n"))[0]["n"]
        before_cons = {r["name"] for r in _run(graph.run_read(
            "SHOW CONSTRAINTS YIELD name RETURN name"))}
        before_idx = {r["name"] for r in _run(graph.run_read(
            "SHOW INDEXES YIELD name RETURN name"))}

        for query in CONSOLE_WRITES:
            try:
                _run(graph.run_console(query))
                raise AssertionError(f"console allowed: {query}")
            except graph.WriteRefused:
                pass

        assert _run(graph.run_read("MATCH (n) RETURN count(n) AS n"))[0]["n"] == before_nodes
        assert {r["name"] for r in _run(graph.run_read(
            "SHOW CONSTRAINTS YIELD name RETURN name"))} == before_cons
        assert {r["name"] for r in _run(graph.run_read(
            "SHOW INDEXES YIELD name RETURN name"))} == before_idx
        assert _run(graph.run_read(
            "MATCH (c:Company) RETURN c.denomination AS d"))[0]["d"] == "Colruyt Group"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_console_allows_reads_and_returns_graph_shapes():
    tmp = _fresh_store()
    try:
        _seed()
        rows = _run(graph.run_console(
            "MATCH (c:Company)-[r]->(a) RETURN c, r, a"))
        assert len(rows) == 1
        projection = graph.collect_graph(rows)
        assert len(projection["nodes"]) == 2
        assert len(projection["relationships"]) == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_concurrent_requests_share_the_one_connection():
    """Relate connections are thread-affine; the executor must keep every
    statement on the thread that opened the store."""
    tmp = _fresh_store()
    try:
        _seed()

        async def hammer():
            return await asyncio.gather(*[
                graph.run_read("MATCH (c:Company {cbe_number:$k}) RETURN c.denomination AS d",
                               k="0400378485")
                for _ in range(25)
            ])

        results = asyncio.run(hammer())
        assert len(results) == 25
        assert all(r[0]["d"] == "Colruyt Group" for r in results), results
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



# Every exotic type Relate can hand back. The bug this pins: `to_jsonable`
# enumerated the types it knew and returned anything else untouched, so a
# value it had never seen travelled intact to FastAPI's encoder and took the
# whole request down with a 500. A datetime with a named IANA zone comes back
# as relate.Temporal rather than a stdlib datetime, which is how a company
# search started failing in production on 0.10.0.
EXOTIC = {
    "named_zone_dt": "datetime({year:2020,month:1,day:1,timezone:'Europe/Brussels'})",
    "plain_dt": "datetime('2020-01-01T00:00:00Z')",
    "a_date": "date('2020-01-01')",
    "a_time": "time()",
    "local_time": "localtime()",
    "local_dt": "localdatetime()",
    "a_duration": "duration({months: 2, days: 1})",
    "a_point": "point({x: 4.35, y: 50.85})",
}


def test_every_relate_type_is_json_serialisable():
    """The invariant that was missing: whatever a query returns, the response
    must encode. Not "the types we thought of" — whatever it returns."""
    tmp = _fresh_store()
    try:
        _run(graph.init_schema())
        props = ", ".join(f"{k}: {expr}" for k, expr in EXOTIC.items())
        _run(graph.run_write(f"CREATE (n:Exotic {{{props}}})"))

        # as bare values, and as properties of a returned node
        rows = _run(graph.run_read(
            "MATCH (n:Exotic) RETURN n, " +
            ", ".join(f"n.{k} AS {k}" for k in EXOTIC)))
        json.dumps(rows)  # the assertion: this must not raise

        row = rows[0]
        assert row["named_zone_dt"] == "2020-01-01T00:00+01:00[Europe/Brussels]", row["named_zone_dt"]
        assert row["a_date"] == "2020-01-01", row["a_date"]
        assert row["a_duration"] == "P2M1D", row["a_duration"]
        assert row["a_point"]["x"] == 4.35, row["a_point"]
        assert "srid" in row["a_point"], row["a_point"]
        for key in EXOTIC:
            assert row["n"][key] == row[key], f"{key} differs inside the node"
            assert isinstance(row[key], (str, int, float, bool, dict)), (
                f"{key} came back as {type(row[key]).__name__}, which will not encode")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_graph_projection_of_exotic_types_is_serialisable():
    """The same values reaching the canvas through collect_graph."""
    tmp = _fresh_store()
    try:
        _run(graph.init_schema())
        _run(graph.run_write(
            "CREATE (a:Company {cbe_number:'0400378485', _fetched_at: "
            "datetime({year:2020,month:1,day:1,timezone:'Europe/Brussels'})})"
            "-[r:REGISTERED_AT {since: duration({days: 3})}]->"
            "(b:Address {key:'k'})"))
        rows = _run(graph.run_read("MATCH (a)-[r]->(b) RETURN a, r, b"))
        json.dumps(graph.collect_graph(rows))
        json.dumps(rows)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_console_results_are_serialisable_too():
    """/api/cypher runs user queries, so it meets exotic types first."""
    tmp = _fresh_store()
    try:
        _run(graph.init_schema())
        rows = _run(graph.run_console(
            "RETURN datetime({year:2020,month:1,day:1,timezone:'Europe/Brussels'}) AS dt, "
            "duration({days: 1}) AS dur, point({x:1.0, y:2.0}) AS p"))
        json.dumps(rows)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_unknown_type_degrades_to_a_string():
    """A type nobody has taught this function must not reach the encoder."""
    class Surprise:
        def __str__(self):
            return "surprising"

    assert graph.to_jsonable(Surprise()) == "surprising"
    assert json.dumps(graph.to_jsonable({"k": [Surprise()]})) == '{"k": ["surprising"]}'


def test_plain_values_pass_through_unchanged():
    assert graph.to_jsonable("x") == "x"
    assert graph.to_jsonable(0) == 0
    assert graph.to_jsonable(False) is False
    assert graph.to_jsonable(None) is None
    assert graph.to_jsonable(1.5) == 1.5



# --------------------------------------------------------------------------
# Backup and restore
#
# Restore swaps a directory out from under a live connection, so the tests
# that matter are the ones where it goes wrong: a bad archive must leave the
# running graph exactly as it was, and must not be able to write outside its
# staging directory.
# --------------------------------------------------------------------------


def _seed_named(tag, n):
    _run(graph.init_schema())
    _run(graph.run_write(
        "UNWIND range(1, $n) AS i "
        "MERGE (c:Company {cbe_number: toString(i)}) "
        "SET c.denomination = $tag + ' ' + toString(i), c._fetched_at = datetime() "
        "MERGE (a:Address {key: 'street|' + toString(i % 3)}) "
        "MERGE (c)-[:REGISTERED_AT]->(a)", n=n, tag=tag))


def test_backup_round_trip_preserves_everything():
    tmp = _fresh_store()
    try:
        _seed_named("Original", 40)
        before = _run(graph.run_read(
            "MATCH (n) WITH count(n) AS nodes MATCH ()-[r]->() RETURN nodes, count(r) AS rels"))[0]

        archive = os.path.join(tmp, "backup.rl")
        stats = _run(graph.backup_to_file(archive))
        assert stats["nodes"] == before["nodes"], stats
        assert os.path.getsize(archive) > 0

        # a real .rl bundle, not a tar wearing the extension
        with open(archive, "rb") as handle:
            assert handle.read(8) == graph.RL_MAGIC, "not a .rl bundle"

        # wipe the live graph, then restore it
        _run(graph.run_write("MATCH (n) DETACH DELETE n"))
        assert _run(graph.run_read("MATCH (n) RETURN count(n) AS n"))[0]["n"] == 0

        result = _run(graph.restore_from_file(archive))
        assert result["nodes"] == before["nodes"], result
        assert result["relationships"] == before["rels"], result

        # and the restored store is a working one, not just the right size
        cons = {r["name"] for r in _run(graph.run_read(
            "SHOW CONSTRAINTS YIELD name RETURN name"))}
        assert "company_cbe" in cons, cons
        hits = _run(graph.run_read(
            "MATCH (c:Company) "
            "SEARCH c IN (FULLTEXT INDEX company_names FOR 'Original' LIMIT 100) "
            "SCORE AS score RETURN count(c) AS n"))
        assert hits[0]["n"] == 40, hits
        _run(graph.run_write("MERGE (c:Company {cbe_number: 'post-restore'}) RETURN 1"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_restore_replaces_the_graph_with_a_different_one():
    tmp = _fresh_store()
    try:
        _seed_named("Incoming", 7)
        archive = os.path.join(tmp, "incoming.rl")
        _run(graph.backup_to_file(archive))

        tmp2 = _fresh_store()
        try:
            _seed_named("Resident", 25)
            assert _run(graph.run_read("MATCH (c:Company) RETURN count(c) AS n"))[0]["n"] == 25
            _run(graph.restore_from_file(archive))
            assert _run(graph.run_read("MATCH (c:Company) RETURN count(c) AS n"))[0]["n"] == 7
            names = _run(graph.run_read(
                "MATCH (c:Company) RETURN c.denomination AS d ORDER BY d LIMIT 1"))
            assert names[0]["d"].startswith("Incoming"), names
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _bad_archive(path, build):
    with tarfile.open(path, "w:gz") as tar:
        build(tar)
    return path


def test_bad_archives_are_refused_and_the_graph_survives():
    tmp = _fresh_store()
    try:
        _seed_named("Precious", 12)

        def add(tar, name, body=b"x"):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))

        cases = {
            "neither .rl nor gzip": os.path.join(tmp, "plain.bin"),
            "truncated .rl": os.path.join(tmp, "broken.rl"),
            "no store inside": _bad_archive(
                os.path.join(tmp, "junk.tar.gz"),
                lambda t: add(t, "graph/hello.txt", b"hello")),
            "path traversal": _bad_archive(
                os.path.join(tmp, "evil.tar.gz"),
                lambda t: add(t, "../../escaped", b"bad")),
        }
        pathlib.Path(cases["neither .rl nor gzip"]).write_bytes(b"this is just text")
        # right magic, nothing behind it — the CLI has to reject this, not us
        pathlib.Path(cases["truncated .rl"]).write_bytes(graph.RL_MAGIC + b"\x00" * 64)

        for label, path in cases.items():
            try:
                _run(graph.restore_from_file(path))
                raise AssertionError(f"restore accepted: {label}")
            except graph.RestoreError:
                pass

            rows = _run(graph.run_read("MATCH (c:Company) RETURN count(c) AS n"))
            assert rows[0]["n"] == 12, f"graph damaged by: {label}"

        assert not os.path.exists(os.path.join(tmp, "escaped")), "traversal escaped"
        _run(graph.run_write("MERGE (c:Company {cbe_number: 'still-writable'}) RETURN 1"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_restore_still_accepts_a_tar_gz_backup():
    """Versions 0.11.0 to 0.11.2 produced .tar.gz backups, and someone may
    have tarred the store directory by hand. Neither should be stranded."""
    tmp = _fresh_store()
    try:
        _seed_named("Handmade", 5)
        store = os.path.join(tmp, "graph")
        archive = os.path.join(tmp, "manual.tar.gz")
        _run(graph.run_write("RETURN 1"))
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(store, arcname="graph")
        result = _run(graph.restore_from_file(archive))
        assert result["nodes"] > 0, result
        assert _run(graph.run_read(
            "MATCH (c:Company) RETURN count(c) AS n"))[0]["n"] == 5
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_restore_identifies_a_bundle_by_content_not_by_filename():
    """An upload arrives in a temporary file whose name says nothing about
    what is in it. `relate clone` picks the source layout from the path
    extension, so a bundle handed over as `upload-xyz.tmp` was rejected as a
    missing directory store — a bug the round-trip test missed entirely,
    because it passes a path that already ends in .rl."""
    tmp = _fresh_store()
    try:
        _seed_named("Misnamed", 11)
        proper = os.path.join(tmp, "backup.rl")
        _run(graph.backup_to_file(proper))

        for misleading in ("upload-xyz.tmp", "backup.tar.gz", "noextension"):
            disguised = os.path.join(tmp, misleading)
            shutil.copyfile(proper, disguised)
            tmp2 = _fresh_store()
            try:
                _seed_named("Resident", 3)
                result = _run(graph.restore_from_file(disguised))
                assert result["nodes"] > 0, (misleading, result)
                assert _run(graph.run_read(
                    "MATCH (c:Company) RETURN count(c) AS n"))[0]["n"] == 11, misleading
            finally:
                shutil.rmtree(tmp2, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cli_errors_are_reported_not_swallowed():
    """The CLI appends a 'hint:' line for coding agents. Reporting the last
    line of stderr therefore reports the hint and discards the real error."""
    tmp = _fresh_store()
    try:
        _run(graph.init_schema())
        broken = os.path.join(tmp, "broken.rl")
        pathlib.Path(broken).write_bytes(graph.RL_MAGIC + b"\x00" * 64)
        try:
            _run(graph.restore_from_file(broken))
            raise AssertionError("a truncated bundle should not restore")
        except graph.RestoreError as exc:
            assert "hint:" not in str(exc), f"the hint leaked: {exc}"
            assert "agent-feedback" not in str(exc), f"the hint leaked: {exc}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_backup_is_openable_by_the_relate_cli_alone():
    """The point of the .rl: someone with the backup and no OpenABox can read
    their own data."""
    tmp = _fresh_store()
    try:
        _seed_named("Portable", 9)
        archive = os.path.join(tmp, "portable.rl")
        _run(graph.backup_to_file(archive))
        out = subprocess.run(
            [graph.RELATE_CLI, "--database", archive, "--json",
             "MATCH (c:Company) RETURN count(c) AS n"],
            capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr[:300]
        assert "9" in out.stdout, out.stdout[:300]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  PASS  {name}")
            except AssertionError as exc:
                failures += 1
                print(f"  FAIL  {name}: {exc}")
            except Exception as exc:
                failures += 1
                print(f"  ERROR {name}: {type(exc).__name__}: {exc}")
    asyncio.run(graph.close_store())
    print(f"\n{'FAILED' if failures else 'All graph tests passed'} ({failures} failure(s))")
    sys.exit(1 if failures else 0)
