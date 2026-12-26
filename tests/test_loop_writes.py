"""The check that keeps changes of a store off the event loop. It runs with every test."""

import asyncio
import contextlib

import pytest

from app.persistence.factory import create_canonical_repositories
from tests import conftest, loop_writes

pytestmark = [pytest.mark.ci_tier("fast")]

SOURCE = """
def save(database):
    with database.transaction():
        pass


async def handle(database):
    try:
        save(database)
    except AssertionError:
        pass


async def handle_in_a_thread(database):
    await database.writer.run(save, database)


async def later(loop, database):
    loop.call_soon(save, database)
"""


@pytest.fixture
def program():
    """New code of the program, which no list names."""
    names = {}
    exec(compile(SOURCE, str(loop_writes.ROOT / "app/new.py"), "exec"), names)
    return names


@pytest.fixture
def database():
    # The repositories own the file. It goes when they do.
    repositories = create_canonical_repositories("memory")
    yield repositories.database


@pytest.mark.parametrize("name", ["handle", "later"])
def test_a_new_change_on_the_event_loop_is_found_and_named(program, database, name):
    async def exercise():
        loop = asyncio.get_running_loop()
        await program[name](*([loop] if name == "later" else []), database)
        await asyncio.sleep(0)

    asyncio.run(exercise())
    found = loop_writes.take()
    owner = "handle" if name == "handle" else "save"
    assert found.startswith(f"app/new.py:{owner} changes canonical.sqlite3 on the event loop:")
    assert "app/persistence/database.py:LocalSQLite.transaction" in found
    assert not loop_writes.take()


def test_a_change_in_a_thread_is_accepted(program, database):
    asyncio.run(program["handle_in_a_thread"](database))
    program["save"](database)
    assert not loop_writes.take()


def functions(code):
    """The qualified names in a compiled module."""
    for constant in code.co_consts:
        if hasattr(constant, "co_qualname"):
            yield constant.co_qualname
            yield from functions(constant)


@pytest.mark.parametrize("reason", loop_writes.REMAINING)
def test_the_list_names_only_functions_that_exist(reason):
    for name in loop_writes.REMAINING[reason]:
        path, function = name.split(":")
        code = compile((loop_writes.ROOT / path).read_text(encoding="utf-8"), path, "exec")
        assert function in functions(code), f"take out {name}"


def test_a_name_has_one_reason():
    names = [name for group in loop_writes.REMAINING.values() for name in group]
    assert len(names) == len(set(names))


def test_a_found_change_fails_the_test_that_made_it():
    teardown = conftest.pytest_runtest_teardown()
    next(teardown)
    loop_writes._seen["app/new.py:save"] = "app/new.py:save changes canonical.sqlite3 on the event loop"
    with pytest.raises(AssertionError, match="app/new.py:save changes"), contextlib.suppress(StopIteration):
        teardown.send(None)
    assert not loop_writes.take()
