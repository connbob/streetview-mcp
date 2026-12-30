"""Unit tests for client pacing, separate pano semaphore, and retry backoff."""

import json
import time

import pytest

from streetview_mcp.client import StreetViewClient


@pytest.mark.asyncio
async def test_retry_backoff_recovers_on_transient_errors():
    client = StreetViewClient(
        max_concurrency=2,
        request_delay_s=0.0,
        max_rps=0.0,
        max_retries=2,
        retry_base_s=0.05,
    )
    attempts = 0

    async def flaky():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise json.JSONDecodeError("Simulated HTML 429 page", "<html>", 0)
        return "ok"

    res = await client._run_with_retry(flaky)
    assert res == "ok"
    assert attempts == 3


@pytest.mark.asyncio
async def test_rate_pacing_enforces_min_interval():
    client = StreetViewClient(
        max_concurrency=4,
        request_delay_s=0.0,
        max_rps=20.0,  # 50 ms minimum interval
        max_retries=0,
    )
    t0 = time.monotonic()
    for _ in range(3):
        await client._run_with_retry(lambda: _async_noop())
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.09


async def _async_noop() -> None:
    return None
