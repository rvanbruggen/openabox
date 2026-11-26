import os

_KEY_NAME = "CBE_API_KEY"

CBE_BASE_URL = "https://cbeapi.be/api"
DEFAULT_LANG = os.environ.get("OPENABOX_LANG", "nl")

# How long a hydrated Company node is trusted before we consider re-fetching.
# The register changes slowly and the point of the cache is not to re-hit the
# API for records already held, so this is deliberately long.
CACHE_TTL_DAYS = int(os.environ.get("OPENABOX_CACHE_TTL_DAYS", "90"))

# National Bank Central Balance Sheet Office — the source of shareholder,
# director and participation data. The Consult portal needs no credentials; the
# official web services do, and setting a key switches the client over.
CBSO_CONSULT_URL = "https://consult.cbso.nbb.be"
CBSO_WS_URL = "https://ws.cbso.nbb.be"

# Filings change once a year, so a hydrated ownership record is trusted far
# longer than nothing — but not forever, since a company can file late or file
# a correction.
CBSO_CACHE_TTL_DAYS = int(os.environ.get("OPENABOX_CBSO_TTL_DAYS", "180"))

# Where the embedded Relate store lives. A directory, not a single .rl file:
# the single-file format refuses to be opened at all while a writer holds it,
# which would make `relate query` against a running stack impossible. A
# directory store allows read-only opens alongside the writer, so the graph
# stays inspectable from a shell without stopping the API.
RELATE_DATABASE = os.environ.get("RELATE_DATABASE", "/data/graph")


def cbe_api_key() -> str | None:
    value = os.environ.get(_KEY_NAME)
    return value.strip() if value else None


def cbso_subscription_key() -> str | None:
    """Key for the official NBB web services, if one has been obtained.

    Absent, the client falls back to the credential-free Consult portal, which
    is fine for interactive use and not fine for bulk.
    """
    value = os.environ.get("CBSO_SUBSCRIPTION_KEY")
    return value.strip() if value else None
