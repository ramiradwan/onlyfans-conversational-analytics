"""Watchdogs for tests that wait for work to finish."""

import asyncio


TEST_WAIT_SECONDS = 30


async def wait_for_test_state(predicate):
    async with asyncio.timeout(TEST_WAIT_SECONDS):
        while not predicate():
            await asyncio.sleep(0.01)
