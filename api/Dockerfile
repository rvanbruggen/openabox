FROM python:3.12-slim

WORKDIR /srv

# relate-db ships manylinux2014 abi3 wheels for x86_64 and aarch64, so this is
# a download rather than a build: no compiler, no Rust toolchain, no JVM.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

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
