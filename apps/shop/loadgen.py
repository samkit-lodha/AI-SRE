"""Sends a steady stream of quote requests, at a rate that ignores slow replies."""

import asyncio
import itertools
import os
import time
import uuid

import httpx

TARGET = os.environ["TARGET_URL"]
RATE = float(os.environ.get("REQUESTS_PER_SECOND", "20"))
MAX_IN_FLIGHT = int(os.environ.get("MAX_IN_FLIGHT", "200"))
SKUS = itertools.cycle(["mug", "shirt", "poster", "sticker"])


async def main() -> None:
    counts: dict[str, int] = {}
    in_flight: set[asyncio.Task] = set()
    # No keep-alive: each request opens a connection, so the Service spreads load over all pods.
    limits = httpx.Limits(max_keepalive_connections=0, max_connections=MAX_IN_FLIGHT)

    async with httpx.AsyncClient(timeout=10, limits=limits) as client:

        async def send(sku: str) -> None:
            params = {"sku": sku, "quantity": 2, "quote_id": uuid.uuid4().hex}
            try:
                result = str((await client.get(f"{TARGET}/quote", params=params)).status_code)
            except httpx.HTTPError as error:
                result = type(error).__name__
            counts[result] = counts.get(result, 0) + 1

        next_send = last_report = time.monotonic()
        while True:
            if len(in_flight) < MAX_IN_FLIGHT:
                task = asyncio.create_task(send(next(SKUS)))
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)
            else:
                counts["skipped"] = counts.get("skipped", 0) + 1
            now = time.monotonic()
            if now - last_report >= 10:
                print(f"rate={RATE:g}/s in_flight={len(in_flight)} last_10s={counts}", flush=True)
                counts.clear()
                last_report = now
            next_send = max(next_send + 1 / RATE, now - 1)
            await asyncio.sleep(max(0.0, next_send - now))


asyncio.run(main())
