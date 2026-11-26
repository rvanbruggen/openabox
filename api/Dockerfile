FROM python:3.12-slim

WORKDIR /srv

# relate-db ships manylinux2014 abi3 wheels for x86_64 and aarch64, so this is
# a download rather than a build: no compiler, no Rust toolchain, no JVM.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The Relate CLI, for backups. The Python wheel carries the engine but no
# binary, and `relate clone` is the only way to copy a store that is documented
# as consistent while the store is open — which this one always is, since the
# application holds the writer lease for as long as it runs. It also writes the
# native single-file .rl bundle, so a backup opens in any Relate tool without
# being unpacked first.
#
# Pinned to a release asset and checked against the SHA-256 the release
# publishes, rather than piping an install script into a shell: the build
# should fail on an unexpected binary, not run it. TARGETARCH is supplied by
# BuildKit and matches the asset names (amd64 / arm64). Fetched with the Python
# already in the image, so there is no apt layer for curl.
ARG RELATE_VERSION=1.3.0
ARG TARGETARCH=amd64
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) sha=a278193a61c03e514d61469b1dc12ad440dc96a8ded4f70e05012514e714b281 ;; \
      arm64) sha=a8b5d3727787d42daad37fea7e4e1f176d15a8a6c3cf082cb2eb57920bbcd86e ;; \
      *) echo "No Relate CLI published for $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    url="https://github.com/relatedb/relate/releases/download/v${RELATE_VERSION}/relate-linux-${TARGETARCH}"; \
    python -c "import urllib.request,sys; urllib.request.urlretrieve(sys.argv[1], '/usr/local/bin/relate')" "$url"; \
    echo "$sha  /usr/local/bin/relate" | sha256sum -c -; \
    chmod +x /usr/local/bin/relate; \
    relate --version

COPY app ./app

EXPOSE 8000

# One process, deliberately. The embedded store grants a single writer lease
# per directory, so a second process in this container — a uvicorn reloader
# alongside its worker, or `--workers 2` — would fail to open the graph with
# `storage locked`. Hence no --reload and no --workers.
#
# The read-only bind mount of ./api/app still earns its keep: a `git pull` on
# the host followed by `docker compose restart api` picks the new code up
# without a rebuild. It is one command instead of none, which is the price of
# having the database in-process.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
