"""Sample shop service: returns price quotes and exposes Prometheus metrics."""

import asyncio
import logging
import os
import time
from collections import OrderedDict

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pricing import price_for
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("shop")

VERSION = os.environ.get("APP_VERSION", "dev")

# Read at import time, so an invalid value stops the process at startup.
DB_POOL_SIZE = int(os.environ.get("DB_POOL_SIZE", "4"))
DB_QUERY_SECONDS = float(os.environ.get("DB_QUERY_SECONDS", "0.1"))
CACHE_ENTRIES = int(os.environ.get("CACHE_ENTRIES", "800"))
CACHE_ENTRY_BYTES = 100_000

REQUESTS = Counter("http_requests_total", "HTTP requests", ["path", "status"])
LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration",
    ["path"],
    buckets=(0.05, 0.1, 0.15, 0.25, 0.5, 1, 2, 3, 5, 10),
)
BUILD_INFO = Gauge("app_build_info", "Running release", ["version"])
BUILD_INFO.labels(VERSION).set(1)
# How busy the database connections are, as real services report it. Counters of seconds rather than
# gauges, so that short bursts between scrapes still show up.
DB_CONNECTIONS = Gauge("db_pool_connections", "Database connections in the pool")
DB_CONNECTIONS.set(DB_POOL_SIZE)
DB_BUSY = Counter("db_pool_busy_seconds", "Time database connections spent running queries")
DB_WAIT = Counter("db_pool_wait_seconds", "Time requests spent waiting for a free database connection")

app = FastAPI(title="shop", version=VERSION)
db_pool = asyncio.Semaphore(DB_POOL_SIZE)
quote_cache: OrderedDict[str, bytearray] = OrderedDict()


def remember(quote_id: str) -> None:
    """Keep the most recent rendered quotes in memory, oldest dropped first."""
    quote_cache[quote_id] = bytearray(b"q" * CACHE_ENTRY_BYTES)
    while len(quote_cache) > CACHE_ENTRIES:
        quote_cache.popitem(last=False)


@app.middleware("http")
async def observe(request: Request, call_next):
    if request.url.path != "/quote":
        return await call_next(request)
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        log.exception("unhandled error path=%s query=%s", request.url.path, request.url.query)
        response = JSONResponse({"error": "internal error"}, status_code=500)
    LATENCY.labels("/quote").observe(time.perf_counter() - started)
    REQUESTS.labels("/quote", str(response.status_code)).inc()
    return response


@app.get("/quote")
async def quote(sku: str, quantity: int = 1, quote_id: str = ""):
    # Stands in for a database query on a connection pool of fixed size.
    asked = time.perf_counter()
    async with db_pool:
        got = time.perf_counter()
        DB_WAIT.inc(got - asked)
        await asyncio.sleep(DB_QUERY_SECONDS)
        DB_BUSY.inc(time.perf_counter() - got)
    total = price_for(sku, quantity)
    remember(quote_id or f"{sku}-{time.time_ns()}")
    return {"sku": sku, "quantity": quantity, "total": total, "version": VERSION}


@app.get("/healthz")
async def healthz():
    return {"status": "ok", "version": VERSION}


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


log.info("starting version=%s db_pool_size=%d cache_entries=%d", VERSION, DB_POOL_SIZE, CACHE_ENTRIES)
