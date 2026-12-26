"""The way the event loop changes a store."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import copy_context
from functools import partial
from typing import ParamSpec, TypeVar


P = ParamSpec("P")
T = TypeVar("T")


class WriterClosed(RuntimeError):
    """The program is closing and starts no further change."""

    detail = "closing"


class StoreWriter:
    """Takes the changes of one store in the order they arrive, one at a time, each in a thread.

    Steps that nothing may come between are one change. Between two changes of one caller, others have their turn.

    A caller that is cancelled while it waits has changed nothing. A change that has started runs to its end and
    keeps the turn until then, whoever still waits for its result.
    """

    def __init__(self) -> None:
        self.open()

    def open(self) -> None:
        """Begin with the program, whose event loop is the only one that the turn then serves."""
        self._turn, self._closed = asyncio.Lock(), False

    @asynccontextmanager
    async def turn(self) -> AsyncIterator[None]:
        """Hold the turn for steps that stay on the loop."""
        async with self._turn:
            self._require_open()
            yield

    async def run(self, change: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        turn, loop = self._turn, asyncio.get_running_loop()
        await turn.acquire()
        try:
            self._require_open()
            work = loop.run_in_executor(None, partial(copy_context().run, change, *args, **kwargs))
        except BaseException:
            turn.release()
            raise
        work.add_done_callback(lambda _: turn.release())
        return await asyncio.shield(work)

    async def close(self) -> None:
        """Refuse everyone who waits, and return when the running change has ended."""
        self._closed = True
        async with self._turn:
            pass

    def _require_open(self) -> None:
        if self._closed:
            raise WriterClosed("The store takes no more changes")
