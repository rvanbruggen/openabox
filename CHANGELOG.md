# Changelog

All notable changes to OpenABox. Versions follow [semantic versioning](https://semver.org).
While the major version is 0, the interface may change between minor versions.

## [0.12.0] — 2026-11-26

### Fixed
- **Backups taken while the app was running were not guaranteed to be
  consistent.** Versions 0.11.0 to 0.11.2 tarred the store directory from under
  a live writer, and the About page called that safe. Relate's storage
  documentation says a copy of a directory store is a complete backup only
  while no process has it open, because a copy cannot tell whether a commit is
  in flight — so there was a window in which a backup could capture a torn
  state. It passed every test I ran, which is exactly why it shipped. Backups
  are now taken with `relate clone`, the method documented as consistent
  against a store that is being written.

### Changed
- **A backup is now a native `.rl` bundle, not a `.tar.gz`.** One file that any
  Relate tool opens directly — `relate query --database openabox-graph-….rl` —
  with nothing to unpack and no OpenABox needed. Clone reads the write-ahead
  log, so a company ingested a second before the backup is in it, and it needs
  no pause: the alternative fix, closing the store around a tar, would have
  cost about 270 ms of downtime per backup on a 50,000-node store.
- The image installs the Relate CLI (~35 MB) to do this. It is downloaded in
  the Dockerfile from a pinned release asset and verified against the SHA-256
  the release publishes, rather than piping an install script into a shell, so
  the build fails on an unexpected binary instead of running it. `TARGETARCH`
  picks amd64 or arm64; the download uses the Python already in the image, so
  there is no apt layer for curl.
- Restore accepts `.rl` bundles, the `.tar.gz` backups that 0.11.0 to 0.11.2
  produced, and an archive made by hand from the store directory. The format is
  decided by the file's leading bytes, not its name.
- **Both fulltext searches use the `SEARCH` clause** instead of the deprecated
  `db.index.fulltext.queryNodes`. `LIMIT` is required inside the clause, so the
  row cap moved from the end of each query into the search itself; it now caps
  index hits rather than output rows, which is the same number here because the
  joins collapse back to one row per result.

### Added
- Three regression tests for bugs found while building this:
  a bundle must be identified by its leading bytes rather than its filename
  (an upload arrives in a temp file whose name says nothing, and `relate clone`
  reads the layout from the path extension — the round-trip test missed this
  because it passes a path already ending in `.rl`); CLI errors must survive
  being reported (the CLI appends a `hint:` line for coding agents, so taking
  the last line of stderr reported the hint and discarded the real error); and
  a store must be recognised before it has ever checkpointed, since
  `manifest.json` is written by a checkpoint and a young store has only its
  write-ahead log.

### Notes
- The live store stays a directory. A `.rl` refuses a read-only open while a
  writer holds it, so making the store itself a bundle would cost both the
  shell inspection described in the README and the pause-free cloning this
  release depends on.
- `relate clone --to-snapshot-format json` converts a store to a readable
  `graph.json`, if you ever want to look at the whole graph as text. It is
  about four times the size of the parquet form.

## [0.11.2] — 2026-11-26

### Fixed
- The About page's record card showed the source as `github.com/rvanbruggen`,
  which is a user profile rather than this repository. The link always pointed
  at the right place; only the text people could read was wrong. It now says
  `github.com/rvanbruggen/openabox`.

## [0.11.1] — 2026-11-26

### Changed
- **The About page is laid out properly.** It was a single narrow column
  centred in a full-width panel, which at desktop widths left it stranded in
  the middle of an empty field with nothing anchoring it. It is now a masthead
  with the installation's own record stamped beside it, then two columns: a
  sticky section index standing where the results sidebar normally stands, and
  prose at a readable measure. The page has a maximum width of its own, so it
  stops growing before the text does.
- The pair of registers now gets drawn rather than described: the CBE register
  and the National Bank filings on either side of the enterprise number they
  meet on, which is the fact the whole application rests on.
- Copy rewritten throughout — shorter sentences, and section titles that say
  what the reader gets ("Running it yourself", "Your copy of the graph")
  instead of naming the subject.
- The section index highlights whatever you are reading, via an
  IntersectionObserver rather than a scroll handler, so it costs nothing while
  the page is not open.
- Backup and restore are now two panels divided by a hairline rather than two
  rounded cards, with the destructive one marked by a rule above it. The button
  is only a file picker; nothing is lost until the confirmation is answered,
  so colouring it red would have overstated it.
- Dropped the uppercase section headings on this page. Everything else keeps
  the existing palette and type, unchanged.

### Added
- A **Third-party licences** section in the README, listing the five direct
  dependencies and their licences — Relate is Apache 2.0, the rest are MIT or
  BSD, all permissive and compatible with this project's MIT licence. It also
  records where Apache 2.0's obligations actually land: on distributing a built
  image, not on publishing this source. The About page says the same in a
  sentence.

### Fixed
- The masthead headline broke onto five lines. Its measure was set in `ch` on
  the containing block, which resolves against that block's 14px base rather
  than the 39px headline inside it. Both measures are now set explicitly.
- Below 900px the index rail is dropped and the register diagram stacks, rather
  than being squeezed into three columns.

## [0.11.0] — 2026-11-26

### Added
- **An About tab.** A third view beside Graph and Table, explaining what the
  application does, which register supplies what (and what neither supplies),
  how the cache-first rule works, and what someone needs in order to run it —
  Docker, and a free CBE API key. It states plainly that there is no login in
  front of the API and that filings contain private individuals' home
  addresses. The running version is read from `/health` like everything else,
  so the page cannot claim a version the backend is not serving.
- **Backup and restore, from the About tab or over HTTP.**
  `GET /api/backup` streams the whole graph as a gzipped tar;
  `POST /api/restore` takes one back and replaces the graph with it. Backing up
  is safe while the app is in use.

  The archive is a tar of the store directory rather than a `.rl` bundle.
  Relate's single-file bundle is produced by `relate clone`, a CLI command, and
  the Python wheel ships no binary — using it would have meant installing the
  Relate CLI into the image for this one feature. The tar carries the same
  thing: nodes, relationships, constraints and the fulltext indexes. It opens
  directly in Relate without OpenABox, and an archive made by hand with `tar`
  restores just as well as one this app produced.

  Restore is ordered so that a bad archive cannot cost you the graph: it is
  unpacked into a staging directory and opened read-only to prove it is a
  working store *before* the live store is touched. Only then is the connection
  closed and the directory swapped, and a failure during the swap moves the
  previous store back and reopens it. The replaced store is kept as
  `graph.replaced` until the next restore. A file that is not a gzip, an
  archive with no store in it, and one containing `../` path escapes are each
  refused with a 400, with the running graph untouched.

  Both operations run on the database thread. Since the executor has a single
  worker, no query can be in flight while the store is read or swapped, so no
  locking of our own is needed.

- Four tests covering the round trip, replacement by a different graph,
  hand-rolled archives, and all three malformed-archive cases.

### Fixed
- `relate.Path` (the graph path type) was shadowing `pathlib.Path` in
  `graph.py`, which surfaced the moment anything in that module touched the
  filesystem. The filesystem one is now imported as `FsPath`.
- Searching while the About tab is open returns to the graph, instead of
  filling a sidebar that About hides.

### Notes
- `/api/backup` and `/api/restore` are unauthenticated, like every other
  endpoint. On a reachable host that means anyone can download the whole graph
  or replace it, which makes `OPENABOX_BIND=127.0.0.1` more worth setting than
  it already was. The About page and the README both say so.

## [0.10.1] — 2026-11-26

### Fixed
- **Company search returned HTTP 500 on 0.10.0.** `GET /api/search` — and any
  other endpoint returning a node whose properties include a timestamp written
  in a named time zone — failed with
  `TypeError: Object of type Temporal is not JSON serializable`.

  Relate maps most temporals onto stdlib types, but a datetime carrying a named
  IANA zone (`Europe/Brussels` rather than a bare `+01:00` offset) comes back as
  its own `relate.Temporal`. Which form `datetime()` produces depends on how the
  host resolves its zone, so the same code serialises cleanly on macOS and fails
  in a Linux container — which is why this survived the 0.10.0 test pass and the
  live NBB ingest, and appeared only on deployment.

  `to_jsonable` now maps `Temporal` (to its lossless ISO-8601 `text`, zone
  included), `Duration` (ISO-8601, e.g. `P2M1D`) and `Point` (a `{srid, x, y}`
  object), and `datetime.time` alongside `date` and `datetime`.

  The underlying flaw was larger than the missing type. `to_jsonable` ended in a
  bare `return value`, so **any** type it had not been taught passed straight
  through to FastAPI's encoder and took the whole request down. It now admits
  only `str`, `int`, `float`, `bool` and `None` unchanged, and coerces anything
  else to a string with a logged warning. A gap in serialisation degrades one
  field instead of returning a 500 for the request.

  No data migration is needed: existing stores are read correctly by the fixed
  code, and cache TTL comparisons were never affected, since those are evaluated
  in Cypher rather than in Python.

### Added
- Five regression tests in `api/tests/test_graph.py`, including one that asserts
  every temporal, duration and point Relate can return is JSON-serialisable both
  as a bare value and as a node property — the invariant 0.10.0 lacked. The
  previous tests checked the types the test data happened to contain, which is
  precisely why they passed while production did not.

## [0.10.0] — 2026-11-26

### Changed
- **The graph is embedded. One container instead of two.** The Neo4j service is
  gone; the store is now [Relate](https://relatedb.ai), which runs in-process
  inside the API via `relate-db`. There is no database server to operate, no
  Bolt port, no password, no APOC install and no JVM to size. A store of 50,000
  companies with both fulltext indexes measured ~90 MB resident, against the
  2 GB heap plus 1 GB page cache the old stack reserved before answering a
  single query — so the stated requirement drops from ~3 GB of RAM to ~300 MB.
- `docker-compose.yml` publishes one service. `neo4j-data` and `neo4j-logs` are
  replaced by a single `relate-data` volume holding the store as a plain
  directory, which is also the only thing left to back up.
- `NEO4J_PASSWORD`, `NEO4J_HTTP_PORT`, `NEO4J_BOLT_PORT`, `NEO4J_HEAP_MAX`,
  `NEO4J_HEAP_INITIAL` and `NEO4J_PAGECACHE` are no longer read. `RELATE_DATABASE`
  replaces `NEO4J_URI`/`NEO4J_USER`/`NEO4J_PASSWORD` and defaults to
  `/data/graph`.
- `GET /health` reports graph counts under `graph` rather than `neo4j`. The UI
  reads the new key; nothing else in the response changed.
- The Cypher console's read-only guarantee is now enforced by the engine
  differently, and the UI hint says so. Neo4j refused writes in a read
  transaction; Relate embedded has no such mode, so `graph.run_console` runs
  every statement in an explicit transaction and **always rolls it back**, then
  reads the statement's own counters to decide whether it wrote. A write
  returns HTTP 400 naming the counters that fired, and changes nothing. The
  guarantee was verified against `CREATE`, `DETACH DELETE`, a bulk `SET`,
  relationship `DELETE`, `DROP CONSTRAINT`, `DROP INDEX`, `CREATE INDEX` and
  `CREATE CONSTRAINT` — all contained. Still no keyword blocklisting.
- Ingestion's multi-statement writes moved from `session.execute_write` to
  `graph.run_write_tx`, which keeps the same atomicity: a company and its
  addresses, cities, forms and establishments still land together or not at
  all.

### Removed
- **The Neo4j Browser.** There is no database UI on port 7474 any more. The
  graph is queried from the Cypher console in the app, or read-only from a
  shell against the store directory — see *Inspecting the graph from a shell*
  in the README.
- `uvicorn --reload` in the container, and any `--workers` above 1. Relate
  grants one writer lease per store, so a second process in the container fails
  to open the graph with `storage locked`. The code is still bind-mounted, so a
  deploy is `git pull` plus `docker compose restart api` — one command instead
  of none.
- The `neo4j` Python driver, replaced by `relate-db==1.3.0`. Its manylinux
  wheels mean the image still builds without a compiler.

### Added
- `api/tests/test_graph.py` — 11 tests over the new store layer: schema
  application and re-application, `MERGE` idempotency, fulltext search,
  `to_jsonable` for nodes, relationships and paths, the `elementId()`
  round-trip that `/api/graph/expand` depends on, transaction atomicity on
  failure, and the console write-guard across all eight write shapes. The
  suite previously had no coverage of the storage layer at all.
- An upgrade path in the README for anyone with a populated `neo4j-data`
  volume, using `relate pull`.

### Notes
- Relate keeps the whole graph and its indexes in memory, with no paging or
  spill to disk. At this app's scale that is the point rather than a problem,
  but it is a hard ceiling where Neo4j's was soft.
- Database access is serialised through one connection on one thread, because
  only one connection may hold a store even within a single process. For a
  single-user tool that is an acceptable trade; it does mean one slow query
  delays the next.
- Verified end to end against the live NBB: five filings ingested into a fresh
  embedded store, 43 companies, 11 external entities, three people, 36
  participations and 13 shareholdings, with re-ingestion leaving node and
  relationship counts unchanged — so ingestion is still idempotent.

## [0.9.0] — 2026-08-16

### Added
- **The search scope dropdown lists what can actually be searched.** It still
  offered Auto, Name, CBE nr, NACE and Address — unchanged since before people
  became searchable, so the one genuinely new capability had no entry. The
  scopes are now grouped and complete: *Company*, *Person* and *Company or
  person* under **By name**, *CBE / VAT nr* and *NACE code* under **By
  identifier**, *Address* under **By location**. Each carries its own
  placeholder.
- `GET /api/search` takes `scope=all|companies|people`. `scope=people` never
  calls the register — there is nothing there to ask for — so it is cheap and
  cannot fail on a missing API key.
- The *live* checkbox is **disabled** under the Person scope, with the hint
  saying why: people come only from ingested filings, so a re-query is an offer
  that cannot be honoured. Disabled rather than hidden, since a control that
  vanishes is more confusing than one visibly not applicable.
- `GET /api/graph/external?key=` returns a foreign party's neighbourhood, and a
  **Searching** section in the README documents every scope and the two
  ambiguities Auto has to resolve.

### Fixed
- **Foreign parties in search results rendered as `undefined` and led nowhere.**
  A company named in a filing but absent from the Belgian register has no CBE
  number; the results list printed that missing number as the identifier, and
  the row linked to `/api/graph/company/undefined`. They now show their country
  and national identifier (`LU LU22559064`), are marked with their own colour,
  and open through the new external-entity endpoint.

## [0.8.1] — 2026-08-16

### Fixed
- **The documented update command silently did not update anything.** README
  *Updating* gave `git pull && docker compose up -d`. Application code is
  bind-mounted, so the pull does put the new files inside the container — but
  `up -d` only recreates a container when its *configuration* changes, and a
  release touching no ports, volumes or environment leaves the compose spec
  identical. Compose reports the service up-to-date, does nothing, and the
  running process carries on with the old code already imported. Nothing errors;
  the version in the UI header simply never moves. Observed on the 0.7.0 → 0.8.0
  deployment, which reported 0.7.0 from a host whose files were at 0.8.0.

  *Updating* now leads with `docker compose restart api`, explains why `up -d`
  is not enough, tells you to confirm against `GET /health` — which reads the
  version from the code actually loaded, so it cannot agree with disk unless the
  restart took — and gives the right command per kind of change:

  | What changed | Command |
  |---|---|
  | Application code only | `docker compose restart api` |
  | `requirements.txt` | `docker compose up -d --build` |
  | `docker-compose.yml` or `.env` | `docker compose up -d` |

  It also notes that schema changes are applied at API startup, so a restart
  covers those, and that the browser needs a hard reload because the stylesheet
  and script are served without cache-busting.

### Added
- **The API reloads itself when its source changes.** `--reload` in the
  Dockerfile makes the read-only bind mount of `./api/app` mean something: a
  `git pull` on the host is picked up by the running container within a second
  or two, rather than sitting there invisibly until someone restarts it. This
  removes the whole class of failure above, not just its documentation.
  `--reload-dir /srv/app` confines the watcher to the mounted source, since
  unscoped it would also watch `site-packages` — a large tree that never
  changes here. No new dependency: `watchfiles` already ships with
  `uvicorn[standard]`.

  **Upgrading from 0.8.0 or earlier takes one rebuild** — `docker compose up -d
  --build` — because the flag is part of the image. After that `git pull` is
  enough.

## [0.8.0] — 2026-08-16

### Added
- **The search box finds people, not just companies.** Shareholders and
  directors extracted from NBB filings are now searchable by name, listed
  alongside company hits with what each person owns and directs. Selecting one
  puts them on the canvas with their stakes, their mandates and their home
  address. Backed by a new `person_names` full-text index; `GET /api/search`
  gained a `people` array and `GET /api/graph/person?key=` returns one person's
  neighbourhood.
- **An Architecture section in the README** — the local containers and the
  remote sources, a table of what each source supplies and what it does not,
  the cache-first request flow, and how records enter and are refreshed:
  the provenance properties, both TTLs, and why `_hydrated` and `as_of` are
  load-bearing rather than incidental.

### Changed
- **The *live* checkbox says what it does.** A line under the search bar states
  which source the next search will use and what it costs: *cached — answers
  from your own graph, free and instant*, or *live — asks the CBE register
  again and stores the answer. Spends one API call per page of results*. One
  word and a tooltip did not convey that one of the two spends quota.

### Fixed
- **A failed register call discarded person matches.** With *live* ticked and
  the register unreachable, `/api/search` raised rather than returning the
  people the graph could already answer — so searching a director's name
  errored where the same search without *live* returned hits. The upstream
  failure is now reported in a `note` alongside those results, and still raises
  when there is nothing else to show.
- People are searched locally whatever `refresh` says. They come only from
  filings already ingested and no register endpoint serves them, so skipping
  them under *live* would have made them vanish for no reachable reason.
- Someone who both owns and directs the same company was listed against it
  twice in the search results.

## [0.7.0] — 2026-08-16

### Fixed
- **Right-clicking a node expanded it before you chose anything.** The
  `mousedown` handler did not check which button was pressed, so a right-click
  started a drag that `mouseup` then completed as a click — and a click on a
  node means "expand". Opening the context menu therefore fetched and drew the
  node's neighbours on its own. Because the canvas had already changed
  identically before any item was picked, all three menu items appeared to do
  the same thing. They never did: *Investigate ownership* fetches a filing and
  adds owners and directors, *Financials over time* fetches several years and
  only opens the side panel, and *Expand neighbours* draws what the graph
  already holds without touching the network. The handler now ignores
  non-primary buttons; left-click still expands exactly as before.
- Each menu item now carries a sub-label saying what it costs and what it
  changes — two reach the NBB, one is local; two alter the graph, one does not.
  The names alone did not distinguish them, which is what made the bug above
  read as "these are duplicates" rather than "something else is firing".

### Changed
- *Investigate shareholders* is now *Investigate ownership*: it has always also
  returned directors, participations and the auditor.
- [shareholders.md](shareholders.md) is marked **implemented** rather than
  "research complete, nothing implemented", with a table mapping each part of
  the research to the module that now does it, and a note on the two things the
  research got wrong — the participations note being less useful than the filing
  form's own shareholder section, and coverage being more uneven than three
  samples suggested.

### Changed — deployment
- **The repository no longer assumes the machine it was written on.** The README
  gave the author's Docker host by IP address as the place the stack lives, so
  the install instructions only worked for one person. It now documents
  requirements, a clone-and-run install, every configuration variable, network
  exposure, updating, removal and troubleshooting — all against `localhost`,
  with the note that another host on your network differs by hostname only. The
  UI already called the API on its own origin, so no code had a base URL to
  un-hardcode.
- **Host, ports and Neo4j memory are configuration, not constants.**
  `OPENABOX_BIND`, `OPENABOX_API_PORT`, `NEO4J_HTTP_PORT`, `NEO4J_BOLT_PORT`,
  `NEO4J_HEAP_INITIAL`, `NEO4J_HEAP_MAX` and `NEO4J_PAGECACHE` all take their
  previous values as defaults, so an existing deployment is unaffected — but a
  host with a busy port 8000 or less RAM to spare no longer needs the compose
  file edited. `OPENABOX_BIND=127.0.0.1` keeps an instance off the network
  entirely, which the README now recommends where only the host itself needs
  access.
- **`docker compose up` works on a fresh clone with no `.env` present.** The API
  service required that file to exist and refused to start without it; it is now
  declared optional, so the stack comes up and the missing key is reported by
  the lookup that needs it. This requires Docker Compose v2.24 or newer, which
  the README states as a requirement.
- [`.env.example`](.env.example) documents every variable the app reads, grouped
  by what it affects, including the ones that were only discoverable by reading
  `config.py`: `OPENABOX_CACHE_TTL_DAYS` and `OPENABOX_LANG`.

### Added
- `api/.dockerignore`, so local `__pycache__`, virtualenvs and test files stay
  out of the image.
- A **Citing the source** section in the README, documenting the NBB source
  links shipped in 0.6.0 — what each one points at, why both PDF and CSV are
  offered, and why a filing identified by reference number rather than GUID
  shows no link.
- `/api/company/{cbe}/financials` now returns `enterprise_url`.

### Fixed
- **The NBB portal address was hardcoded in the frontend.** `enterprise_url()`
  existed in [`cbso_client.py`](api/app/cbso_client.py) but nothing called it,
  while `app.js` built the same URL from a literal — so the one address that
  `CBSO_CONSULT_URL` was supposed to own lived in two places, and changing the
  configured value would have left the UI pointing at the old host. The link is
  now built server-side and passed through, on the same rule as the version,
  the licence and the browse registry. Absent from an older cached response, the
  Sources block omits the footer link rather than emitting `href="undefined"`.

### Removed
- **The legacy environment-variable name for the CBE key.** `config.py` read a
  second, hyphenated name left over from the first `.env` this project had, and
  it named that key in the source of a public repository. Only `CBE_API_KEY` is
  read now. **An `.env` still using the old name must rename that line**, or the
  API starts with no key and every register lookup fails — `GET /health` reports
  `cbe_api_key_configured: false` when that has happened.

## [0.6.0] — 2026-08-16

> **Corrected after tagging.** This entry originally recorded the NBB citation
> links as groundwork that "nothing calls yet, so they change no behaviour".
> That described commit `bf785ca` in isolation, not the tag: by `v0.6.0` the
> financials panel rendered a Source column and a Sources block, and
> `/api/company/{cbe}/financials` returned `source_urls` on every row. The
> behaviour did change, and the entry now says so.
>
> This is the mirror of the 0.4.0 problem recorded under 0.5.0. There a tag
> shipped more than its changelog mentioned; here a note asserted that a shipped
> feature was inert — worse, because it is the kind of line you would trust
> later while wondering why the links were not appearing.

### Added
- **Table browser.** A *Graph / Table* switch in the header swaps the canvas for
  a sortable, filterable table of anything in the graph: companies, people,
  addresses, cities, establishments, NACE codes, legal forms, legal situations
  and filings — plus **shareholdings** and **directorships**, which are edges
  and so had no home on a canvas that shows one company at a time. Clicking a
  row loads that record onto the graph, so the two views feed each other.
- `GET /api/browse` returns the table registry; `GET /api/browse/{table}`
  returns one page with its total, and `GET /api/browse/{table}/export.csv`
  returns the whole filtered set. The UI builds its tabs, headers and sort
  defaults from the registry rather than hardcoding them, on the same rule as
  the version and licence.
- **Per-column filters** on top of a free-text search across the table. Numeric
  columns accept comparisons (`>25`, `<=100`); a bare number reads as *at
  least*, because the question behind typing 1 into an Owners column is "which
  have any?".
- **CSV export** of exactly the rows on screen — same filters, same sort. Capped
  at 10 000 rows, and the button says which of the two it is offering rather
  than handing over a truncated file that looks complete.
- **Open in console** hands the Cypher the table just ran to the existing
  console, so the table is a way into the query language rather than a
  replacement for it.
- [`api/tests/test_browse.py`](api/tests/test_browse.py) — 22 tests covering
  registry integrity, the rejection of unknown tables, columns and sort keys,
  filter-operator parsing and CSV flattening.
- **Source links in the financials panel.** Every figure shown is derived, so
  the panel cites the filings it was derived from: a *Source* column linking
  each year to that year's accounts as published, and a *Sources* block listing
  every filing in all three formats the NBB serves — PDF (the document as
  published), XBRL, and CSV (the flattened rubriek codes this app parses) —
  each with its reference number, plus a link to the company's full filing list.
  The shareholder panel links its filing too. `source_urls` is returned by
  `/api/company/{cbe}/financials` and `/api/company/{cbe}/shareholders`.
- `enterprise_url()` and `deposit_urls()` in
  [`cbso_client.py`](api/app/cbso_client.py) build those links, with 4 tests in
  [`api/tests/test_cbso_client.py`](api/tests/test_cbso_client.py). The two NBB
  backends identify a filing differently — Consult by GUID, the official web
  services by reference number — and only the GUID resolves publicly, so a
  reference number yields **no link** rather than one that 404s. A dead citation
  is worse than none: it implies the source was checked.

### Fixed
- `.menu-note` was scoped as `.menu .menu-note`, so every note outside the
  right-click menu — the "figures are as filed" line, the shareholder panel's
  disclaimer — rendered at full body size instead of 11px muted. The type rules
  are now unscoped and only the menu's padding is scoped.

### Notes
- **Every table lists the local cache, not the register.** Each carries a scope
  line saying so, and the companies table exposes `_hydrated` as a column: a
  company known only because someone else's filing named it has to be visibly a
  stub, or 400 rows read as a claim about Belgium.
- Counts that cross a filing-derived edge count **distinct parties, not edges**.
  Ownership edges are merged on `as_of`, so a company that has filed five years
  running carries five `SHAREHOLDER_OF` edges from one owner — a plain edge
  count would report that owner as five.
- Cypher cannot parameterise a label or a property name, so the browse endpoint
  builds its query as a string. Read-only transactions do not close that hole.
  Every entity, column and sort key is therefore resolved against a server-side
  registry and rejected if unknown; only filter *values* travel as parameters.
- Commit `bf785ca` is titled "groundwork, not yet wired up". That described the
  commit, not the tag — the wiring followed in the same release. Corrected in
  the note at the top of this entry; the message itself is already pushed and
  left alone.

## [0.5.1] — 2026-08-16

### Added
- **MIT licence.** [LICENSE](LICENSE) holds the full text; the code is provided
  as is, without warranty or guarantee of any kind.
- **Licence footer in the UI.** A colophon under the console bar states the
  copyright, links to the licence, and carries the warranty disclaimer plus a
  note that CBE and NBB register data is not guaranteed accurate, complete or
  current.
- Licence constants live in [`api/app/version.py`](api/app/version.py) next to
  `__version__`, on the same single-source-of-truth rule: `GET /health` reports
  `license`, `license_url`, `copyright` and `disclaimer`, `/docs` renders
  FastAPI `license_info`, and the UI footer fills itself from `/health`. The
  footer's markup carries the MIT terms statically, so a failed health call
  leaves a correct footer standing rather than blanking it.
- A **Licence** section in the README, separating what the MIT licence covers
  (this code) from what it does not (the register data flowing through it).

## [0.5.0] — 2026-08-16

### Added
- **Shareholders, directors and participations, from the NBB.** The CBE register
  has none of this; the annual accounts filed with the National Bank's Central
  Balance Sheet Office have all of it, as structured XBRL.
  `GET /api/company/{cbe}/shareholders` fetches a company's latest filing and
  writes `SHAREHOLDER_OF`, `DIRECTOR_OF`, `HOLDS_PARTICIPATION`,
  `CONSOLIDATED_BY` and `AUDITED_BY` edges. Legal persons carry their CBE
  number in the filing, so they join straight onto existing `Company` nodes —
  no name matching. Parties not already known are created unhydrated, which is
  how the graph grows past the companies explicitly searched for.
- **Right-click investigation in the UI.** Right-click any company node for
  *Investigate shareholders*, *Financials over time*, or *Expand neighbours*.
- **Ownership rendering.** Ownership edges carry direction arrows and are
  captioned with the percentage instead of the relationship name. Ownership is
  solid, control is dashed, and thicker lines mean larger stakes.
- **Financial history panel.** `GET /api/company/{cbe}/financials` returns a
  per-year series — turnover, result, operating result, equity, liabilities,
  total assets, FTE — shown as charts in a right-hand panel, including equity
  vs liabilities with the equity ratio.
- `GET /api/graph/company/{cbe}/ownership` returns just the ownership
  neighbourhood, so an investigation adds that and not the whole graph.
- `Deposit` and `ExternalEntity` node types, with constraints. Every ownership
  edge records the filing it came from.

### Fixed
- **Share counts were being zeroed.** Filings report voting rights twice on the
  same axis, split between rights linked to securities and rights not linked;
  the second is almost always 0. Reading whichever fact arrived last silently
  set every shareholding to zero.
- **Natural persons were splitting into two nodes.** Filers disagree about
  which name field is which — Achilles Dott files surnames in the surname
  dimension, Korys NV filed Willem Colruyt as surname "Willem", first name
  "Colruyt". Person keys now sort the name parts, so one director stays one
  node. This bug shipped in 0.4.0; graphs built with that version should
  re-ingest.
- Treasury shares make a company its own shareholder, which sent
  variable-length ownership queries round in circles and reported the same
  owner at several depths. Self-loops are now excluded from path traversals.
- `/api/company/{cbe}/connections` was querying edge types that never existed
  (`OFFICER_OF`, `FOUNDED`) and so always returned nothing.

### Notes
- **0.4.0 shipped part of this feature undocumented.** The shareholder backend
  was mid-development when that release was cut, so `identity.py`, `ingest.py`,
  `main.py`, `graph.py` and `test_xbrl.py` went out with it — including the
  person-key bug fixed above. 0.4.0's changelog describes only the pagination
  fix. Nothing in 0.4.0 was broken, but it was not what the tag claimed.
- Rubriek codes are **not comparable across filing models**: `9900` is unused
  in the full scheme and means *gross margin* in the abbreviated one, so it is
  never read as the operating result. Only `9901` is.
- Metrics absent from a filing stay absent rather than becoming 0 — abbreviated
  and micro filings do not disclose turnover, and capital-less BVs have no
  capital code. A zero would plot as a real collapse.
- Shareholder disclosure is **not** limited to listed companies, which is what
  this project assumed and had wrong. But coverage is genuinely uneven: Korys
  NV's filing omits the shareholder section entirely. How often the fields are
  populated across a random sample of Belgian filers is still unmeasured — see
  [shareholders.md](shareholders.md).
- The public Consult portal is used without credentials and its terms rule out
  systematic downloading, so ingestion is strictly cache-first. Setting
  `CBSO_SUBSCRIPTION_KEY` switches to the official (free) web services.

## [0.4.0] — 2026-08-16

### Fixed
- **Address and NACE searches were silently returning only the first page.**
  Both upstream endpoints are properly paginated — 25 per page with `total`
  and `last_page` — but the client read `data` once and discarded the rest.
  `/api/nace/62010/companies` was therefore answering with 25 companies out
  of 29,273, presented as if complete. The client now follows pages up to a
  `max_pages` bound (default 4 = 100 records, max 40), and every response
  carries a `pagination` block reporting `total`, `pages_fetched` and
  `truncated`. The UI states "Showing X of Y" whenever the set was cut short.

### Notes on upstream behaviour
- `street` matches as a **prefix**: `street=Edingense` returns the same 145
  results as `street=Edingensesteenweg`.
- Filtering by city name is broader than by post code, because a municipality
  spans several: `street=Edingensesteenweg&city=Halle` gives 145, while
  `post_code=1500` gives 104 (Halle also covers 1501 and 1502).
- Address search, unlike name search, returns a genuine paginator — so it is
  the endpoint to use for exhaustive queries.

## [0.3.0] — 2026-08-16

### Added
- **Click an address to see every company there.** Selecting an `Address` node
  lists its occupants in the sidebar, split into *registered office here* and
  *establishment here* — being registered at an address is a different claim
  from operating a site there, and merging the two would hide it. Each entry
  loads that company's graph, and "Add all to canvas" pulls them in at once.
- Selecting a `City` node lists the companies registered in that postal area.
- `GET /api/address/companies?key=` and `GET /api/city/companies?key=`.

### Changed
- Replaced `GET /api/address/{key}/companies`, which returned bare name lists
  and took the key as a path segment even though keys contain `|`.

## [0.2.1] — 2026-08-16

### Fixed
- The search box was collapsing to a few characters wide. It sat in one flex
  row with the logo, wordmark, version, mode select, button, live checkbox and
  the quota readout, and carried `min-width: 0`, so every other element took
  width from it first. Search now has its own full-width row, a `320px`
  minimum, larger text and a visible focus ring; the quota readout moved up
  beside the brand.
- Address fields no longer shrink below a readable width either.

## [0.2.0] — 2026-08-16

### Changed — breaking
- **`City` is now a node.** `Address` no longer carries `post_code` or `city`;
  they moved onto `(:City)` reached via `(:Address)-[:IN_CITY]->(:City)`.
  Cities are keyed by country + post code, because the register files one post
  code under several names (`1040` is both *Etterbeek* and *Brussel*) while one
  name spans many post codes (Antwerpen has nine). Every spelling seen is kept
  in `City.aliases`, so searching either name finds the node.
- Address search matches the locality against all aliases, and returns the
  city alongside each result.
- Dropped the now-meaningless `address_post_code` index; added `city_post_code`
  and `city_name`.

**Migration:** address keys are unchanged, but existing `Address` nodes keep
stale `post_code` / `city` properties and have no `:IN_CITY` edge. Clear the
graph and re-run your searches:

```bash
docker compose exec neo4j cypher-shell -u neo4j -p openabox-local "MATCH (n) DETACH DELETE n"
```

### Added
- Cardboard-box visual identity: logo, SVG favicon, and a kraft-brown palette
  over a white graph canvas, in both light and dark modes.
- Saved queries for companies per city and post codes filed under several names.

### Fixed
- Address fields appeared in every search mode: `#address-fields` had a
  `display` rule, which outranks the browser's `[hidden]` styling, so the
  attribute had no effect. A global `[hidden] { display: none !important; }`
  now keeps the attribute authoritative everywhere.
- Address inputs have visible labels instead of placeholders truncated by a
  cramped header.

## [0.1.0] — 2026-08-16

First tagged release. Company lookup and graph exploration work end to end
against the live CBE register; shareholder data is not yet ingested.

### Added
- Docker Compose stack: Neo4j 5.26 Community (APOC, persistent volumes) and a
  FastAPI service.
- CBE API client covering all ten endpoints, with rate-limit tracking.
- Graph model with addresses as first-class building-level nodes, so
  shared-premises detection is a traversal rather than a string comparison.
- Address canonicalisation folding case, accents, punctuation, abbreviations,
  compound/split street types and municipality disambiguators (11 unit tests).
- Ingestion recording `_source` / `_fetched_at` provenance and a `_hydrated`
  flag separating "company exists" from "full record held".
- Search by name, CBE/VAT number, NACE code and address — all cache-first, so
  repeat queries do not spend API quota.
- Web UI at `/`: force-directed graph canvas with expand, pin, zoom and pan,
  plus a Cypher console with saved queries. No build step and no CDN.
- Read-only Cypher endpoint, enforced by Neo4j's transaction access mode
  rather than by keyword filtering.
- Reserved edge types for the shareholder work: `HOLDS_PARTICIPATION`,
  `FOUNDED` and `OFFICER_OF`, with `/connections` already querying them.

### Known limitations
- No shareholder, director or financial data — the CBE API does not expose it.
  See the data sources table in the README.
- Upstream name search is capped at 10 results with no pagination.
- Auto search mode resolves a short all-digit term to a NACE code; it is
  ambiguous with a postal code, so use Address mode for the latter.
- The canvas force layout is O(n²); expect it to slow past a few hundred
  visible nodes.
