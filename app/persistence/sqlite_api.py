"""SQLCipher DB-API facade used by every application SQLite consumer."""

from __future__ import annotations

import re
from collections.abc import Iterator

from sqlcipher3 import dbapi2 as _dbapi


Binary = _dbapi.Binary
Connection = _dbapi.Connection
Cursor = _dbapi.Cursor
DataError = _dbapi.DataError
DatabaseError = _dbapi.DatabaseError
Error = _dbapi.Error
IntegrityError = _dbapi.IntegrityError
InterfaceError = _dbapi.InterfaceError
InternalError = _dbapi.InternalError
NotSupportedError = _dbapi.NotSupportedError
OperationalError = _dbapi.OperationalError
ProgrammingError = _dbapi.ProgrammingError
Row = _dbapi.Row
Warning = _dbapi.Warning
SQLITE_CORRUPT = _dbapi.SQLITE_CORRUPT
SQLITE_DENY = _dbapi.SQLITE_DENY
SQLITE_ERROR = _dbapi.SQLITE_ERROR
SQLITE_FUNCTION = _dbapi.SQLITE_FUNCTION
SQLITE_INTERRUPT = _dbapi.SQLITE_INTERRUPT
SQLITE_NOTADB = _dbapi.SQLITE_NOTADB
SQLITE_OK = _dbapi.SQLITE_OK
SQLITE_READ = _dbapi.SQLITE_READ
SQLITE_SELECT = _dbapi.SQLITE_SELECT
connect = _dbapi.connect
sqlite_version = _dbapi.sqlite_version


def script_statements(script: str) -> Iterator[str]:
    """Split a script for execution inside an open transaction, which executescript would commit."""

    start = 0
    for semicolon in re.finditer(";", script):
        if _dbapi.complete_statement(script[start:semicolon.end()]):
            yield script[start:semicolon.end()]
            start = semicolon.end()
    # An unfinished statement must still reach SQLite and fail there.
    yield script[start:]


def require_cipher(connection: Connection) -> str:
    """Return the SQLCipher version or fail closed for an unencrypted driver."""

    row = connection.execute("PRAGMA cipher_version").fetchone()
    version = "" if row is None or row[0] is None else str(row[0]).strip()
    if not version:
        raise OperationalError("SQLCipher support is unavailable")
    return version
