import csv
import io
import logging
import os
import shutil
import tempfile
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import browse, cbso_client, config, financials, graph, ingest, xbrl
from .address import address_key, normalise_street
from .cbe_client import CBEClient, CBEError
from .cbso_client import CBSOClient, CBSOError
from .version import (
    __copyright__,
    __disclaimer__,
    __license__,
    __license_url__,
    __version__,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

client: CBEClient | None = None
cbso: CBSOClient | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global client, cbso
    await graph.init_schema()
    client = CBEClient()
    cbso = CBSOClient()
    yield
    if client:
        await client.aclose()
    if cbso:
        await cbso.aclose()
    await graph.close_store()


app = FastAPI(
    title="OpenABox",
    description=(
        "Local Belgian company graph, backed by the CBE register and an "
        "embedded Relate store.\n\n"
        f"{__copyright__}. MIT licensed. {__disclaimer__} The data comes from "
        "third-party registers and carries no accuracy guarantee either."
    ),
    version=__version__,
    license_info={"name": __license__, "url": __license_url__},
    lifespan=lifespan,
)

STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html")


class CypherRequest(BaseModel):
    query: str
    params: dict = Field(default_factory=dict)


class ExpandRequest(BaseModel):
    element_id: str
    limit: int = Field(default=50, ge=1, le=300)


def _client() -> CBEClient:
    if client is None:
        raise HTTPException(status_code=503, detail="Client not ready")
    return client


def _cbso() -> CBSOClient:
    if cbso is None:
        raise HTTPException(status_code=503, detail="CBSO client not ready")
    return cbso


def _clean_cbe(value: str) -> str:
    return value.replace(".", "").replace(" ", "").removeprefix("BE")


@app.get("/health")
async def health():
    counts = await graph.run_read(
        """
        MATCH (c:Company) WITH count(c) AS companies
        MATCH (a:Address) WITH companies, count(a) AS addresses
        RETURN companies, addresses
        """
    )
    return {
        "status": "ok",
        "version": __version__,
        # Served alongside the version for the same reason: the UI renders
        # whatever the running code says rather than hardcoding either.
        "license": __license__,
        "license_url": __license_url__,
        "copyright": __copyright__,
        "disclaimer": __disclaimer__,
        "graph": counts[0] if counts else {},
        "cbe_api_key_configured": bool(config.cbe_api_key()),
        "rate_limit": _client().rate_limit,
    }


@app.get("/api/search")
async def search(
    name: str = Query(..., min_length=2),
    refresh: bool = Query(False, description="Bypass cache and re-query the API"),
    scope: str = Query(
        "all",
        pattern="^(all|companies|people)$",
        description="Narrow the search to one kind of result",
    ),
):
    """Search by company or person name.

    Cache-first: the local full-text index is consulted before spending API
    quota. Note the upstream endpoint caps results at 10 with no pagination,
    so the cache will often be the richer source over time.

    People are always searched locally, whatever `refresh` says. They are
    shareholders and directors read out of NBB filings, and no upstream
    endpoint serves them — so "re-query the register" is not a thing that can
    be done for a person, and skipping them when `refresh` is set would make
    them silently vanish from results. For the same reason `scope=people`
    never calls the register at all: there would be nothing to ask it for.
    """
    people = await _search_people(name) if scope in ("all", "people") else []

    if scope == "people":
        return {"source": "cache", "count": 0, "results": [], "people": people}

    if not refresh:
        cached = await graph.run_read(
            """
            MATCH (node:Company)
            SEARCH node IN (FULLTEXT INDEX company_names FOR $term LIMIT 25)
            SCORE AS score
            OPTIONAL MATCH (node)-[:REGISTERED_AT]->(a:Address)
            RETURN node AS company, a AS address, score
            ORDER BY score DESC
            """,
            term=name,
        )
        if cached or people:
            return {
                "source": "cache",
                "count": len(cached),
                "results": cached,
                "people": people,
            }

    try:
        payloads = await _client().search_by_name(name)
    except CBEError as exc:
        # The register knows nothing about people, so a failed company lookup
        # should not discard person matches the graph could already answer —
        # searching a director's name with `live` ticked would otherwise return
        # an error where a plain search returns hits. The failure is still
        # reported, just not at the cost of the results we do have.
        if people:
            return {
                "source": "cache",
                "count": 0,
                "results": [],
                "people": people,
                "note": f"The register could not be reached ({exc}). "
                        f"Showing people already in your graph.",
            }
        raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))

    await ingest.ingest_many(payloads)
    return {
        "source": "cbeapi",
        "count": len(payloads),
        "results": payloads,
        "people": people,
        "note": "Upstream search returns at most 10 results.",
    }


async def _search_people(name: str) -> list[dict]:
    """Shareholders and directors matching a name, with what they hold.

    The counts are `count(DISTINCT company)`, not a count of edges. Ownership
    edges are merged on `as_of`, so someone who has held the same stake through
    five filed years carries five edges to one company — counting edges would
    report them as owning five companies.

    The row cap sits inside the SEARCH clause rather than at the end of the
    query, because that is where the clause requires it. It therefore caps
    index hits rather than output rows, which is the same number here: the
    joins below collapse back to one row per person.
    """
    return await graph.run_read(
        """
        MATCH (node:Person)
        SEARCH node IN (FULLTEXT INDEX person_names FOR $term LIMIT 15)
        SCORE AS score
        OPTIONAL MATCH (node)-[:SHAREHOLDER_OF]->(owned:Company)
        WITH node, score, collect(DISTINCT owned) AS owned
        OPTIONAL MATCH (node)-[:DIRECTOR_OF]->(led:Company)
        WITH node, score, owned, collect(DISTINCT led) AS led
        RETURN node.key AS key,
               node.name AS name,
               node._key_basis AS key_basis,
               size(owned) AS owns,
               size(led) AS directs,
               // Someone who both owns and directs the same company would
               // otherwise be listed against it twice.
               [c IN owned + [x IN led WHERE NOT x IN owned]
                  | c.denomination][0..4] AS companies,
               score
        ORDER BY score DESC
        """,
        term=name,
    )


@app.get("/api/company/{cbe_number}")
async def get_company(cbe_number: str, refresh: bool = False):
    cbe_number = cbe_number.replace(".", "").replace(" ", "").removeprefix("BE")

    if not refresh:
        cached = await ingest.get_cached_company(cbe_number, config.CACHE_TTL_DAYS)
        if cached:
            return {"source": "cache", "company": cached}

    try:
        payload = await _client().get_company(cbe_number)
    except CBEError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))

    await ingest.ingest_company(payload)
    return {"source": "cbeapi", "company": payload}


@app.get("/api/nace/{code}/companies")
async def companies_by_nace(
    code: str,
    nace_version: str = Query("2008", pattern=r"^(2003|2008|2025)$"),
    refresh: bool = False,
    max_pages: int = Query(4, ge=1, le=40, description="Upstream pages to fetch; 25 per page, 1 request each"),
):
    """Companies carrying a NACE code, cache-first.

    Matches by prefix, mirroring the upstream endpoint: querying "62" also
    returns 620, 6201 and 62010. The version is part of the match because the
    same code describes different activities across versions.
    """
    if not refresh:
        cached = await graph.run_read(
            """
            MATCH (c:Company)-[:HAS_ACTIVITY]->(n:NaceCode)
            WHERE n.code STARTS WITH $code AND n.version = $version
            OPTIONAL MATCH (c)-[:REGISTERED_AT]->(a:Address)
            RETURN DISTINCT c AS company, a AS address,
                   n.code AS nace_code, n.description AS nace_description
            ORDER BY c.denomination LIMIT 200
            """,
            code=code,
            version=nace_version,
        )
        if cached:
            return {"source": "cache", "count": len(cached), "results": cached}

    try:
        payloads, pages = await _client().companies_by_nace(
            code, nace_version, max_pages=max_pages
        )
    except CBEError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))
    await ingest.ingest_many(payloads)
    return {
        "source": "cbeapi",
        "count": len(payloads),
        "results": payloads,
        "pagination": pages,
    }


@app.get("/api/address/search")
async def search_address(
    street: str | None = None,
    house_number: str | None = None,
    city: str | None = None,
    post_code: str | None = None,
    refresh: bool = False,
    max_pages: int = Query(4, ge=1, le=40, description="Upstream pages to fetch; 25 per page, 1 request each"),
):
    """Companies at an address, cache-first.

    The cached branch matches the *canonical* street against the stored
    address key, so a query for "Edingensestwg" finds records filed as
    "Edingensesteenweg" — the same folding that makes the Address nodes merge
    in the first place.

    Upstream, `street` matches as a prefix: "Edingense" returns the same set as
    "Edingensesteenweg". Results are paginated 25 at a time; `max_pages` bounds
    how many requests this spends, and the response reports whether the set was
    truncated.
    """
    if not (street or house_number or city or post_code):
        raise HTTPException(status_code=400, detail="Provide at least one address part")

    # The postcode arrives as free text from the form; validate it here so a
    # stray character produces a readable message rather than a 422 body.
    post_code = (post_code or "").strip() or None
    if post_code and not post_code.isdigit():
        raise HTTPException(status_code=400, detail="Postcode must be numeric")

    if not refresh:
        cached = await graph.run_read(
            """
            MATCH (a:Address)
            WHERE ($street_norm IS NULL OR a.key CONTAINS $street_norm)
              AND ($house_number IS NULL OR a.street_number = $house_number)
            OPTIONAL MATCH (a)-[:IN_CITY]->(ct:City)
            WITH a, ct
            // Match against every spelling seen for the locality: the register
            // files one post code under several names.
            WHERE ($post_code IS NULL OR ct.post_code = $post_code)
              AND ($city IS NULL OR any(n IN coalesce(ct.aliases, [])
                                        WHERE toLower(n) CONTAINS toLower($city)))
            MATCH (a)<-[:REGISTERED_AT|LOCATED_AT]-(x)
            OPTIONAL MATCH (x)<-[:HAS_ESTABLISHMENT]-(owner:Company)
            WITH a, ct, coalesce(owner, x) AS c
            WHERE c:Company
            RETURN DISTINCT c AS company, a AS address, ct AS city
            ORDER BY c.denomination LIMIT 200
            """,
            street_norm=normalise_street(street) or None,
            house_number=house_number,
            city=city,
            post_code=post_code,
        )
        if cached:
            return {"source": "cache", "count": len(cached), "results": cached}

    try:
        payloads, pages = await _client().search_by_address(
            street=street,
            house_number=house_number,
            city=city,
            post_code=int(post_code) if post_code else None,
            max_pages=max_pages,
        )
    except CBEError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))
    await ingest.ingest_many(payloads)
    return {
        "source": "cbeapi",
        "count": len(payloads),
        "results": payloads,
        "pagination": pages,
    }


@app.get("/api/company/{cbe_number}/connections")
async def connections(cbe_number: str):
    """Companies connected to this one, answered entirely from the graph.

    All three branches are live once the company's annual accounts have been
    ingested via /shareholders. Each returns the `as_of` date of the filing the
    link came from, because "shares a shareholder" is only ever true as of some
    balance sheet date.
    """
    cbe_number = _clean_cbe(cbe_number)
    return {
        "shared_address": await graph.run_read(
            """
            MATCH (c:Company {cbe_number: $cbe})-[:REGISTERED_AT]->(a:Address)
                  <-[:REGISTERED_AT]-(other:Company)
            WHERE other <> c
            RETURN other.cbe_number AS cbe_number,
                   other.denomination AS denomination,
                   a.full_address AS address
            ORDER BY denomination LIMIT 100
            """,
            cbe=cbe_number,
        ),
        # Owners are Company or Person alike, so the holder is left unlabelled
        # and its display name coalesced — a family holding and an individual
        # are the same kind of answer to "who else do they own?".
        "shared_shareholder": await graph.run_read(
            """
            MATCH (c:Company {cbe_number: $cbe})<-[s1:SHAREHOLDER_OF]-(holder)
                  -[s2:SHAREHOLDER_OF]->(other:Company)
            // A company holding its own shares is a real edge worth keeping,
            // but as a *via* it just says "c is connected to what c owns" —
            // and `other <> holder` drops the same company's treasury stake
            // being reported as a company it co-owns with itself.
            WHERE other <> c AND holder <> c AND other <> holder
            RETURN other.cbe_number AS cbe_number,
                   other.denomination AS denomination,
                   coalesce(holder.denomination, holder.name) AS via,
                   s1.pct AS pct_here, s2.pct AS pct_there,
                   s1.as_of AS as_of_here, s2.as_of AS as_of_there
            ORDER BY pct_there DESC LIMIT 100
            """,
            cbe=cbe_number,
        ),
        "shared_officer": await graph.run_read(
            """
            MATCH (c:Company {cbe_number: $cbe})<-[d1:DIRECTOR_OF]-(officer)
                  -[d2:DIRECTOR_OF]->(other:Company)
            WHERE other <> c AND officer <> c AND other <> officer
            RETURN other.cbe_number AS cbe_number,
                   other.denomination AS denomination,
                   coalesce(officer.denomination, officer.name) AS via,
                   labels(officer) AS via_labels,
                   d1.role_label AS role_here, d2.role_label AS role_there,
                   d2.as_of AS as_of
            ORDER BY denomination LIMIT 100
            """,
            cbe=cbe_number,
        ),
        # A company can be reached through ownership without sharing a direct
        # shareholder: parent, subsidiary, or sibling under a common parent.
        "ownership_chain": await graph.run_read(
            """
            MATCH path = (c:Company {cbe_number: $cbe})
                         <-[:SHAREHOLDER_OF*1..3]-(root)
            // Treasury shares make a company its own shareholder, which sends
            // a variable-length walk round in circles and reports the same
            // owner at two different depths. Drop self-loops from the path.
            WHERE NOT (root)<-[:SHAREHOLDER_OF]-()
              AND all(r IN relationships(path)
                      WHERE startNode(r) <> endNode(r))
            RETURN [n IN nodes(path) |
                        coalesce(n.denomination, n.name)] AS chain,
                   [r IN relationships(path) | r.pct] AS pcts
            ORDER BY size(chain) DESC
            LIMIT 25
            """,
            cbe=cbe_number,
        ),
    }


@app.get("/api/company/{cbe_number}/shareholders")
async def shareholders(
    cbe_number: str,
    refresh: bool = Query(False, description="Re-fetch the filing from the NBB"),
):
    """Shareholders, directors and participations from the latest filing.

    Cache-first, on the same principle as the CBE endpoints: the NBB is asked
    once per company and the answer is then served from the local graph. That
    is not only a speed matter — the Consult portal's terms rule out systematic
    downloading, so re-fetching on every page view would be a misuse of it.
    """
    cbe_number = _clean_cbe(cbe_number)

    if not refresh:
        cached = await ingest.get_cached_deposit(cbe_number, config.CBSO_CACHE_TTL_DAYS)
        if cached and cached.get("deposit"):
            return {"source": "cache", **cached}

    try:
        deposit = await _cbso().latest_parsable_deposit(cbe_number)
    except CBSOError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))

    if deposit is None:
        return {
            "source": "nbb-cbso",
            "deposit": None,
            "shareholders": [],
            "directors": [],
            "participations": [],
            "note": (
                "No machine-readable filing at the NBB. The company may never "
                "have filed, or its filings predate XBRL and exist only as "
                "scanned images."
            ),
        }

    try:
        raw = await _cbso().fetch_xbrl(deposit["id"])
    except CBSOError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))

    try:
        parties = xbrl.parse_parties(io.BytesIO(raw))
    except ET.ParseError as exc:
        # A ZIP-typed filing can wrap the instance rather than be one. Report it
        # rather than pretending the company has no shareholders.
        raise HTTPException(
            status_code=502,
            detail=f"Filing {deposit['id']} is not a parsable XBRL instance: {exc}",
        )

    result = await ingest.ingest_deposit(cbe_number, deposit, parties)
    logger.info(
        "Ingested deposit %s for %s: %s", deposit["id"], cbe_number, result["written"]
    )
    by_role = {
        role: [p for p in parties if p["role"] == role]
        for role in ("SHAREHOLDER", "DIRECTOR", "PARTICIPATION", "PARENT", "AUDITOR")
    }
    return {
        "source": "nbb-cbso",
        # Carry the public links alongside the filing so the panel can cite the
        # document these parties were read from, not just name it.
        "deposit": dict(deposit, source_urls=cbso_client.deposit_urls(deposit["id"])),
        "shareholders": by_role["SHAREHOLDER"],
        "directors": by_role["DIRECTOR"],
        "participations": by_role["PARTICIPATION"],
        "parent": by_role["PARENT"],
        "auditors": by_role["AUDITOR"],
        "ingested": result,
    }


@app.get("/api/address/companies")
async def companies_at_address(key: str = Query(..., description="Address.key")):
    """Every company at one address, answered from the graph.

    Registered offices and branches are returned separately: a company whose
    registered office is here is a different claim from one that merely runs
    an establishment here, and collapsing them would hide that.

    The key is taken as a query parameter rather than a path segment because
    it contains `|` separators.
    """
    rows = await graph.run_read(
        """
        MATCH (a:Address {key: $key})
        OPTIONAL MATCH (a)-[:IN_CITY]->(ct:City)
        CALL {
            WITH a
            MATCH (a)<-[:REGISTERED_AT]-(c:Company)
            RETURN collect(DISTINCT {
                cbe_number: c.cbe_number,
                denomination: c.denomination,
                status: c.status
            }) AS registered
        }
        CALL {
            WITH a
            MATCH (a)<-[:LOCATED_AT]-(e:Establishment)<-[:HAS_ESTABLISHMENT]-(c:Company)
            RETURN collect(DISTINCT {
                cbe_number: c.cbe_number,
                denomination: c.denomination,
                establishment_number: e.establishment_number
            }) AS establishments
        }
        RETURN a.key AS key,
               a.full_address AS full_address,
               ct.post_code AS post_code,
               ct.name AS city,
               registered,
               establishments
        """,
        key=key,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Address not in the graph")
    return rows[0]


@app.get("/api/city/companies")
async def companies_in_city(
    key: str = Query(..., description="City.key"),
    limit: int = Query(200, ge=1, le=1000),
):
    """Companies with a registered office in one city (postal area)."""
    rows = await graph.run_read(
        """
        MATCH (ct:City {key: $key})<-[:IN_CITY]-(a:Address)<-[:REGISTERED_AT]-(c:Company)
        RETURN ct.post_code AS post_code, ct.name AS city, ct.aliases AS aliases,
               collect(DISTINCT {
                   cbe_number: c.cbe_number,
                   denomination: c.denomination,
                   address: a.full_address
               })[0..$limit] AS companies
        """,
        key=key,
        limit=limit,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="City not in the graph")
    return rows[0]


# --------------------------------------------------------------------------
# Tabular browsing
# --------------------------------------------------------------------------
#
# Per-column filters arrive as `f.<column>=<value>` rather than as a fixed set
# of parameters, since the columns differ per table. The prefix keeps them from
# ever colliding with sort/skip/limit/q, and every column key is resolved
# against the registry before it goes anywhere near a query.

_FILTER_PREFIX = "f."


def _filters_from(request: Request) -> dict[str, str]:
    return {
        key[len(_FILTER_PREFIX):]: value
        for key, value in request.query_params.items()
        if key.startswith(_FILTER_PREFIX) and value
    }


def _entity_or_404(table: str) -> browse.Entity:
    try:
        return browse.entity(table)
    except browse.BrowseError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/browse")
async def browse_tables():
    """The table registry: what can be listed, and with which columns.

    The UI builds its tabs and headers from this rather than hardcoding them,
    for the same reason it reads the version from /health — a column added here
    appears in the browser without a second edit somewhere else.
    """
    return {"tables": [e.as_dict() for e in browse.ENTITIES.values()]}


@app.get("/api/browse/{table}")
async def browse_rows(
    table: str,
    request: Request,
    sort: str | None = None,
    dir: str = Query("", pattern=r"^(asc|desc)?$"),
    q: str | None = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=browse.MAX_LIMIT),
):
    """One page of a table, with its total and the query that produced it.

    Everything listed here is the **local graph**, not the register: these are
    the records that have been fetched, plus the stubs other companies' filings
    named. The `scope` line travels with the rows so the table cannot be read
    as a claim about Belgium.

    The generated Cypher is returned so the console can pick it up — the table
    is a shortcut into the query language, not a replacement for it.
    """
    entity = _entity_or_404(table)
    filters = _filters_from(request)

    try:
        query, params = browse.rows_query(
            entity, sort=sort, direction=dir or None, q=q,
            filters=filters, skip=skip, limit=limit,
        )
        counting, count_params = browse.count_query(entity, q=q, filters=filters)
    except browse.BrowseError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    rows = await graph.run_read(query, **params)
    totals = await graph.run_read(counting, **count_params)

    return {
        "table": entity.key,
        "label": entity.label,
        "scope": entity.scope,
        "note": entity.note,
        "columns": [c.as_dict() for c in entity.columns],
        "sort": sort or entity.default_sort,
        "dir": dir or entity.default_dir,
        "skip": skip,
        "limit": limit,
        "total": totals[0]["total"] if totals else 0,
        "rows": rows,
        "query": query,
    }


@app.get("/api/browse/{table}/export.csv")
async def browse_export(
    table: str,
    request: Request,
    sort: str | None = None,
    dir: str = Query("", pattern=r"^(asc|desc)?$"),
    q: str | None = None,
):
    """The whole filtered table as CSV, up to EXPORT_LIMIT rows.

    Deliberately not paginated and deliberately capped. The UI reads the total
    from the rows endpoint and says which of the two it is offering, so a
    truncated file is never handed over as if it were complete.
    """
    entity = _entity_or_404(table)
    filters = _filters_from(request)

    try:
        query, params = browse.rows_query(
            entity, sort=sort, direction=dir or None, q=q,
            filters=filters, skip=0, limit=browse.EXPORT_LIMIT,
        )
    except browse.BrowseError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    rows = await graph.run_read(query, **params)

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([c.label for c in entity.columns])
    for row in rows:
        writer.writerow([browse.to_csv_value(row.get(c.key)) for c in entity.columns])

    return Response(
        content=buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="openabox-{entity.key}.csv"',
            "X-Openabox-Rows": str(len(rows)),
        },
    )


@app.post("/api/cypher")
async def run_cypher(request: CypherRequest):
    """Run an arbitrary Cypher query, read-only.

    Read-only is enforced by the engine rather than by pattern-matching the
    query text: the statement runs in a transaction that is always rolled
    back, so a stray write clause changes nothing even though it parsed. See
    graph.run_console.

    Returns both a tabular projection and a graph projection, so the console
    can render whichever suits what the query returned.
    """
    try:
        records = await graph.run_console(request.query, **request.params)
    except Exception as exc:
        # Covers both a bad query and graph.WriteRefused: either way the
        # console gets the reason back and the graph is untouched.
        raise HTTPException(status_code=400, detail=str(exc))
    return {"records": records, "graph": graph.collect_graph(records)}


# An uploaded store is held entirely in memory once opened, so an archive
# larger than this is a mistake rather than a request worth honouring.
MAX_RESTORE_BYTES = 512 * 1024 * 1024


@app.get("/api/backup")
async def download_backup():
    """Download the whole graph as a native Relate `.rl` bundle.

    One file, produced by `relate clone`, holding nodes, relationships,
    constraints and the fulltext indexes. Any Relate tool opens it directly —
    `relate query --database openabox-graph-….rl` — with nothing to unpack and
    no OpenABox needed.

    Taking one does not interrupt anything: clone is consistent against a store
    that is being written, and it reads the write-ahead log, so a company
    ingested a second ago is in the file.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    # `relate clone` refuses a destination that already exists, so hand it a
    # path inside a fresh directory rather than a pre-created temp file.
    workdir = tempfile.mkdtemp(prefix="openabox-backup-")
    path = os.path.join(workdir, f"openabox-graph-{stamp}.rl")
    try:
        await graph.backup_to_file(path)
    except Exception as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        logger.exception("Backup failed")
        raise HTTPException(status_code=500, detail=f"Backup failed: {exc}")
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=os.path.basename(path),
        # The response streams from a temporary file, so it is cleaned up after
        # the last byte goes out rather than before it.
        background=BackgroundTask(lambda: shutil.rmtree(workdir, ignore_errors=True)),
    )


@app.post("/api/restore")
async def upload_restore(request: Request):
    """Replace the whole graph with a previously downloaded backup.

    Takes a `.rl` bundle, and still takes the `.tar.gz` that versions 0.11.0
    to 0.11.2 produced, so an older backup is not stranded. The body is the
    raw file, not a multipart form — that keeps the upload streaming straight
    to disk and saves a dependency.

    **This discards the current graph.** What protects you is not a
    confirmation dialog but the order of operations in `graph.restore_from_file`:
    the archive is unpacked and opened read-only before the live store is
    touched, and the store it replaces is kept alongside as `graph.replaced`.
    """
    handle, path = tempfile.mkstemp(prefix="openabox-restore-", suffix=".tar.gz")
    size = 0
    try:
        with os.fdopen(handle, "wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_RESTORE_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            "That file is larger than "
                            f"{MAX_RESTORE_BYTES // (1024 * 1024)} MB. The whole "
                            "graph is held in memory, so it would not open."
                        ),
                    )
                out.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="No file was uploaded.")
        try:
            result = await graph.restore_from_file(path)
        except graph.RestoreError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logger.exception("Restore failed")
            raise HTTPException(status_code=500, detail=f"Restore failed: {exc}")
    finally:
        if os.path.exists(path):
            os.unlink(path)
    return {"status": "restored", "uploaded_bytes": size, **result}


@app.get("/api/graph/company/{cbe_number}")
async def graph_for_company(cbe_number: str):
    """The immediate neighbourhood of a company, ready for the canvas."""
    cbe_number = cbe_number.replace(".", "").replace(" ", "").removeprefix("BE")
    rows = await graph.run_read(
        """
        MATCH (c:Company {cbe_number: $cbe})
        OPTIONAL MATCH p1 = (c)-[:REGISTERED_AT]->(:Address)
        OPTIONAL MATCH p2 = (c)-[:HAS_ACTIVITY]->(:NaceCode)
        OPTIONAL MATCH p3 = (c)-[:HAS_FORM]->(:JuridicalForm)
        // Co-located companies are the point of the graph, so pull them in
        // directly rather than making the user expand to find them.
        OPTIONAL MATCH p4 = (c)-[:REGISTERED_AT]->(:Address)<-[:REGISTERED_AT]-(:Company)
        OPTIONAL MATCH p5 = (c)-[:REGISTERED_AT]->(:Address)-[:IN_CITY]->(:City)
        RETURN c, p1, p2, p3, p4, p5
        """,
        cbe=cbe_number,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Company not in the graph yet")
    return graph.collect_graph(rows)


@app.get("/api/company/{cbe_number}/financials")
async def financials_series(
    cbe_number: str,
    years: int = Query(8, ge=1, le=20, description="How many filings to pull"),
    refresh: bool = Query(False),
):
    """Key figures for the last N filed years.

    Cache-first per *filing*, not per company: a year already parsed is never
    re-fetched, so extending the range only costs requests for the years not
    already held. Each filing is one CSV download from the NBB.
    """
    cbe_number = _clean_cbe(cbe_number)

    cached = {} if refresh else {
        row["deposit"]["id"]: row["deposit"]
        for row in await ingest.get_cached_financials(cbe_number)
    }

    try:
        deposits = await _cbso().list_deposits(cbe_number, limit=years * 2)
    except CBSOError as exc:
        raise HTTPException(status_code=exc.status_code or 502, detail=str(exc))

    # Consolidated filings restate the whole group and would sit alongside the
    # company's own figures as if they were the same series. Keep the statutory
    # accounts only, newest first, then trim to the requested depth.
    statutory = [
        d for d in deposits
        if d["import_file_type"] in cbso_client.MACHINE_READABLE
        and not (d.get("model_id") or "").startswith("m120")
    ][:years]

    series, fetched = [], 0
    for deposit in reversed(statutory):
        if deposit["id"] in cached:
            series.append(_as_series_row(cached[deposit["id"]], deposit))
            continue
        try:
            metrics = financials.extract(await _cbso().fetch_csv(deposit["id"]))
        except CBSOError as exc:
            logger.warning("Financials for %s failed: %s", deposit["id"], exc)
            continue
        if not metrics:
            continue
        await ingest.ingest_financials(cbe_number, deposit, metrics)
        fetched += 1
        series.append(_as_series_row(financials.derive(metrics), deposit))

    return {
        "cbe_number": cbe_number,
        "metrics": {
            name: {"label": label, "code": code}
            for name, (code, label, _c) in financials.METRICS.items()
        },
        "series": series,
        "fetched": fetched,
        "from_cache": len(series) - fetched,
        # The portal's address is configuration, so the link to the company's
        # filing list is built here rather than assembled again in the browser.
        # It is also the fallback citation when an individual filing has no
        # public URL.
        "enterprise_url": cbso_client.enterprise_url(cbe_number),
        # Filing model is surfaced per year because the abbreviated scheme does
        # not disclose turnover: a missing bar is "not filed", not "zero".
        "note": "Abbreviated and micro filings do not disclose turnover.",
    }


def _as_series_row(metrics: dict, deposit: dict) -> dict:
    known = set(financials.METRICS) | {"equity_ratio", "net_margin"}
    row = {k: v for k, v in dict(metrics).items() if k in known}
    row |= {
        "period_end": (deposit.get("period_end") or "")[:10],
        "year": (deposit.get("period_end") or "")[:4],
        "model_id": deposit.get("model_id"),
        "deposit_id": deposit.get("id"),
        # The NBB's own citation identifier for the filing, worth showing
        # alongside the links so a figure can be quoted without a URL.
        "reference": deposit.get("reference"),
        "source_urls": cbso_client.deposit_urls(deposit.get("id")),
    }
    return financials.derive(row)


@app.get("/api/graph/external")
async def external_graph(key: str = Query(..., description="ExternalEntity.key")):
    """A foreign or unidentified party and what it holds.

    These have no CBE number — they are named in a filing but are not in the
    Belgian register — so they cannot be reached through the company endpoints.
    Without this they would appear in results and then go nowhere.
    """
    rows = await graph.run_read(
        """
        MATCH (e:ExternalEntity {key: $key})
        OPTIONAL MATCH p1 = (e)-[:SHAREHOLDER_OF]->(:Company)
        OPTIONAL MATCH p2 = (e)-[:DIRECTOR_OF]->(:Company)
        OPTIONAL MATCH p3 = (e)-[:REGISTERED_AT]->(:Address)
        RETURN e, p1, p2, p3
        """,
        key=key,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Entity not in the graph")
    return graph.collect_graph(rows)


@app.get("/api/graph/person")
async def person_graph(key: str = Query(..., description="Person.key")):
    """One person and everything they hold or run, ready for the canvas.

    Keyed rather than pathed because a person's key contains `|` separators,
    which do not survive a path segment cleanly — the same reason the address
    and city endpoints take their key as a query parameter.
    """
    rows = await graph.run_read(
        """
        MATCH (p:Person {key: $key})
        OPTIONAL MATCH p1 = (p)-[:SHAREHOLDER_OF]->(:Company)
        OPTIONAL MATCH p2 = (p)-[:DIRECTOR_OF]->(:Company)
        OPTIONAL MATCH p3 = (p)-[:RESIDES_AT]->(:Address)
        RETURN p, p1, p2, p3
        """,
        key=key,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Person not in the graph")
    return graph.collect_graph(rows)


@app.get("/api/graph/company/{cbe_number}/ownership")
async def ownership_graph(cbe_number: str):
    """The ownership neighbourhood of a company, ready for the canvas.

    Kept separate from the generic expand so an investigation adds exactly the
    ownership picture and nothing else. `Deposit` nodes are deliberately left
    out: they are provenance, reachable from any edge's `_deposit`, and putting
    one on the canvas next to every company buries the structure the user asked
    to see.
    """
    cbe_number = _clean_cbe(cbe_number)
    rows = await graph.run_read(
        """
        MATCH (c:Company {cbe_number: $cbe})
        OPTIONAL MATCH p1 = (c)<-[:SHAREHOLDER_OF]-()
        OPTIONAL MATCH p2 = (c)-[:HOLDS_PARTICIPATION]->()
        OPTIONAL MATCH p3 = (c)<-[:DIRECTOR_OF]-()
        OPTIONAL MATCH p4 = (c)-[:CONSOLIDATED_BY]->()
        // One hop further up the ownership chain, so a parent's own owners are
        // visible without a second round trip — that is usually the question
        // behind "who really owns this?".
        OPTIONAL MATCH p5 = (c)<-[:SHAREHOLDER_OF]-()<-[:SHAREHOLDER_OF]-()
        RETURN c, p1, p2, p3, p4, p5
        """,
        cbe=cbe_number,
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Company not in the graph yet")
    return graph.collect_graph(rows)


@app.post("/api/graph/expand")
async def expand_node(request: ExpandRequest):
    """Expand one node's neighbours, capped so a hub cannot flood the canvas."""
    rows = await graph.run_read(
        """
        MATCH (n) WHERE elementId(n) = $element_id
        MATCH p = (n)-[r]-(m)
        RETURN p LIMIT $limit
        """,
        element_id=request.element_id,
        limit=request.limit,
    )
    return graph.collect_graph(rows)


@app.get("/api/address-key")
async def preview_address_key(
    street: str, street_number: str = "", post_code: str = "", city: str = ""
):
    """Debug helper for tuning address canonicalisation."""
    return {
        "key": address_key(
            {
                "street": street,
                "street_number": street_number,
                "post_code": post_code,
                "city": city,
            }
        )
    }
