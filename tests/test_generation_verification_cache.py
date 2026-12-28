"""Keep verification cache settings local without changing storage guarantees."""

import asyncio
from contextlib import nullcontext

import pytest

from app.analytics.database import STARTUP_VALIDATION_CACHE_KIB, startup_validation_cache
from app.persistence import sqlite_api as sqlite3

pytestmark = [pytest.mark.ci_tier('integration')]


@pytest.fixture
def connection():
    value = sqlite3.connect(':memory:', isolation_level=None)
    value.execute('PRAGMA foreign_keys=ON')
    value.execute('PRAGMA synchronous=FULL')
    value.execute('CREATE TABLE pending(value TEXT)')
    value.execute('BEGIN')
    value.execute("INSERT INTO pending VALUES ('synthetic')")
    try:
        yield value
    finally:
        value.close()


def cache_size(connection):
    return connection.execute('PRAGMA cache_size').fetchone()[0]


@pytest.mark.parametrize('initial', [-8000, 800])
@pytest.mark.parametrize('failure', [None, ValueError('synthetic validation'), asyncio.CancelledError()])
def test_startup_validation_cache_restores_exact_caller_state(connection, initial, failure):
    connection.execute(f'PRAGMA cache_size={initial}')
    connection.execute('PRAGMA query_only=ON')
    before = tuple(connection.execute('PRAGMA ' + name).fetchone()[0]
                   for name in ('synchronous', 'foreign_keys', 'query_only'))
    other = sqlite3.connect(':memory:')
    try:
        other_cache = cache_size(other)
        with pytest.raises(type(failure)) if failure is not None else nullcontext():
            with startup_validation_cache(connection):
                assert cache_size(connection) == -STARTUP_VALIDATION_CACHE_KIB
                assert connection.in_transaction
                assert cache_size(other) == other_cache
                if failure is not None:
                    raise failure
        assert cache_size(connection) == initial
        assert cache_size(other) == other_cache
        assert connection.in_transaction
        assert tuple(connection.execute('PRAGMA ' + name).fetchone()[0]
                     for name in ('synchronous', 'foreign_keys', 'query_only')) == before
        assert connection.execute('SELECT COUNT(*) FROM pending').fetchone()[0] == 1
    finally:
        other.close()


def test_matching_startup_cache_does_not_reconfigure(connection):
    connection.execute(f'PRAGMA cache_size={-STARTUP_VALIDATION_CACHE_KIB}')
    statements = []
    connection.set_trace_callback(statements.append)
    with startup_validation_cache(connection):
        pass
    assert not any('cache_size=' in sql for sql in statements)


@pytest.mark.parametrize('failure', [None, asyncio.CancelledError])
def test_matching_startup_cache_restores_a_body_change(connection, failure):
    initial = -STARTUP_VALIDATION_CACHE_KIB
    connection.execute(f'PRAGMA cache_size={initial}')
    error = failure() if failure else None
    with pytest.raises(failure) if failure else nullcontext() as raised:
        with startup_validation_cache(connection):
            connection.execute('PRAGMA cache_size=800')
            if error is not None:
                raise error
    if error is not None:
        assert raised.value is error
    assert cache_size(connection) == initial and connection.in_transaction


def test_shared_static_migration_validator_keeps_its_cache(connection):
    from app.persistence.migrations import MigrationRunner

    connection.execute('PRAGMA cache_size=800')
    MigrationRunner._validate_database(connection)
    assert cache_size(connection) == 800
    assert connection.in_transaction
