"""Processing file observations on isolated Windows stores."""
import ctypes as c
from contextlib import ExitStack, closing, contextmanager
import os
from pathlib import Path
from threading import Thread

import pytest

from app.persistence import private_files as files
from app.persistence.database import SQLiteConfigurationError, LocalSQLite
from tests.kept_connections import connections_kept
from tests.test_sqlite_kept_connections import count, initialize, native_opens, residence, truncate

pytestmark = [pytest.mark.ci_tier('integration'), pytest.mark.windows_compat, pytest.mark.skipif(os.name != 'nt', reason='Windows security')]
SUFFIXES = ('', '-wal', '-shm')
SID = 'S-1-5-12'  # Restricted code


@pytest.fixture
def database(tmp_path):
    root = tmp_path / 'isolated'
    root.mkdir()
    files.apply_private_directory_security(root)
    return initialize(root / 'processing.db')


class _Sid(c.Structure):
    _fields_ = [('sid', c.c_void_p), ('attributes', c.c_uint32)]


def _api():
    api = c.WinDLL('advapi32', use_last_error=True)
    kernel = c.WinDLL('kernel32', use_last_error=True)
    ptr, num, text = c.c_void_p, c.c_uint32, c.c_wchar_p
    kernel.GetCurrentProcess.restype = ptr
    kernel.CloseHandle.argtypes = [ptr]
    kernel.LocalFree.argtypes = [ptr]
    kernel.LocalFree.restype = ptr
    api.OpenProcessToken.argtypes = [ptr, num, ptr]
    api.ConvertStringSidToSidW.argtypes = [text, ptr]
    api.CreateRestrictedToken.argtypes = [ptr, num, num, ptr, num, ptr, num, ptr, ptr]
    api.ImpersonateLoggedOnUser.argtypes = [ptr]
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [text, num, ptr, ptr]
    api.SetFileSecurityW.argtypes = [text, num, ptr]
    return api, kernel


@pytest.fixture
def restricted():
    api, kernel = _api()
    source, token, sid = c.c_void_p(), c.c_void_p(), c.c_void_p()
    try:
        assert api.OpenProcessToken(kernel.GetCurrentProcess(), 0xA, c.byref(source))
        assert api.ConvertStringSidToSidW(SID, c.byref(sid))
        assert api.CreateRestrictedToken(source, 1, 0, None, 0, None, 1,
                                         c.byref(_Sid(sid, 0)), c.byref(token))

        @contextmanager
        def enter():
            if not api.ImpersonateLoggedOnUser(token):
                raise c.WinError(c.get_last_error())
            try:
                yield
            finally:
                if not api.RevertToSelf():
                    raise c.WinError(c.get_last_error())

        yield enter
    finally:
        if sid.value:
            assert not kernel.LocalFree(sid)
        for h in (source, token):
            if h.value:
                assert kernel.CloseHandle(h)


def _grant(path):
    api, kernel = _api()
    descriptor = c.c_void_p()
    user = files._windows_user_sid(api, kernel)
    assert api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f'D:P(A;;FA;;;{user})(A;;FA;;;{SID})', 1, c.byref(descriptor), None)
    try:
        assert api.SetFileSecurityW(str(path), 0x80000004, descriptor)
    finally:
        assert not kernel.LocalFree(descriptor)


def _try(restricted, action):
    with restricted():
        try:
            action()
        except OSError as error:
            return error.winerror
    return 0


def _access(path, create=False):
    kernel = c.WinDLL('kernel32', use_last_error=True)
    ptr, num = c.c_void_p, c.c_uint32
    kernel.CreateFileW.argtypes = [c.c_wchar_p, num, num, ptr, num, num, ptr]
    kernel.CreateFileW.restype = ptr
    kernel.CloseHandle.argtypes = [ptr]
    handle = kernel.CreateFileW(str(path), 0x40000000 if create else 0x80000000,
                                7, None, 1 if create else 3, 0x80, None)
    if handle == ptr(-1).value:
        raise c.WinError(c.get_last_error())
    assert kernel.CloseHandle(handle)


def _actions(path):
    replacement = path.with_name('replacement')
    replacement.write_bytes(b'0')
    _grant(replacement)
    return (lambda: _access(path), lambda: os.replace(replacement, path),
            lambda: path.rename(path.with_name('moved')), path.unlink)


@pytest.mark.parametrize('suffix', SUFFIXES)
def test_restricted_access_control_distinguishes_all_file_operations(database, restricted, suffix):
    root = database.path.parent / 'control'
    root.mkdir()
    _grant(root)
    path = root / ('sample.db' + suffix)
    assert _try(restricted, lambda: _access(path, True)) == 0
    actions = _actions(path)
    _grant(path)
    for action in actions[:3]:
        assert _try(restricted, action) == 0
    path = root / 'moved'
    assert _try(restricted, path.unlink) == 0


@pytest.mark.parametrize('suffix', SUFFIXES)
def test_private_live_files_and_vacant_names(database, restricted, suffix):
    path = Path(str(database.path) + suffix)
    if suffix:
        assert not path.exists()
        assert _try(restricted, lambda: _access(path, True)) == 5
    with residence(database) as owner:
        with database.read(connections=owner) as db:
            assert count(db) == 3
            assert path.is_file()
            for action in _actions(path):
                assert _try(restricted, action) in (5, 32)
        with database.read(connections=owner) as db:
            assert count(db) == 3
        assert truncate(database) == (0, 0, 0)
    if not suffix:
        for action in _actions(path):
            assert _try(restricted, action) == 5
        path.rename(path.with_suffix('.retired'))
    assert not path.exists()
    assert _try(restricted, lambda: _access(path, True)) == 5


@pytest.mark.parametrize('suffix', SUFFIXES)
def test_reopen_checks_a_preexisting_file_before_use(database, restricted, suffix):
    path = Path(str(database.path) + suffix)
    if suffix:
        path.touch()
    _grant(path)
    assert _try(restricted, lambda: _access(path)) == 0
    with residence(database) as owner:
        with pytest.raises(SQLiteConfigurationError):
            with database.read(connections=owner):
                pytest.fail('loose file accepted')
        assert LocalSQLite.open_connection_count(database.path) == 0
        files.apply_private_file_security(path)
        with database.read(connections=owner) as db:
            assert count(db) == 3
        assert _try(restricted, lambda: _access(path)) == 5


@pytest.mark.parametrize('suffix', SUFFIXES)
def test_a_live_permission_change_is_visible_to_a_new_reader(database, restricted, suffix):
    path = Path(str(database.path) + suffix)
    with residence(database) as owner:
        with database.read(connections=owner) as db:
            assert count(db) == 3
        assert _try(restricted, lambda: _access(path)) == 5
        _grant(path)
        assert _try(restricted, lambda: _access(path)) == 0
        with pytest.raises(SQLiteConfigurationError):
            with database.read(connections=owner):
                pytest.fail('loose file accepted')


@pytest.mark.parametrize('warm', [False, True])
@pytest.mark.parametrize('suffix', SUFFIXES)
def test_borrowing_refuses_loose_permissions_before_use(database, monkeypatch, suffix, warm):
    path = Path(str(database.path) + suffix)
    with connections_kept():
        if warm:
            with database.read() as db:
                assert count(db) == 3
        elif suffix:
            path.touch()
        opened = native_opens(database, monkeypatch)
        _grant(path)
        with pytest.raises(SQLiteConfigurationError), database.read():
            pytest.fail('loose file accepted')
        assert not opened and LocalSQLite.open_connection_count(database.path) == 0
        if path.exists():
            with pytest.raises(files.PrivateFileSecurityError):
                files.private_file_identity(path, repair_permissions=False)


def test_a_read_only_inspection_of_the_live_store_opens_private_sidecars(database):
    with closing(database.open_detached(database.path, read_only=True)) as reader:
        assert count(reader) == 3
        for suffix in SUFFIXES:
            assert files.private_file_identity(Path(str(database.path) + suffix), repair_permissions=False)


def test_last_close_revalidates_sidecars_after_concurrent_open(database):
    path = database.path
    results = []
    for _ in range(2):
        with residence(database) as owner:
            with database.read(connections=owner) as db:
                assert count(db) == 3
                def peer():
                    with closing(database.connect()) as other:
                        results.append(count(other))
                worker = Thread(target=peer)
                worker.start()
                worker.join(10)
                assert not worker.is_alive()
            for suffix in SUFFIXES:
                assert files.private_file_identity(Path(str(path) + suffix), repair_permissions=False)
            assert truncate(database) == (0, 0, 0)
        assert not any(Path(str(path) + suffix).exists() for suffix in SUFFIXES[1:])
    assert results == [3, 3]


def test_owner_cannot_alias_a_live_database(database):
    alias = database.path.with_suffix('.other')
    os.link(database.path, alias)
    with residence(database) as owner:
        with pytest.raises(SQLiteConfigurationError):
            with database.read(connections=owner):
                pytest.fail('file with multiple names accepted')


@pytest.mark.parametrize('mode', ['cold', 'nested', 'exclusive'])
@pytest.mark.parametrize('operation', ['read', 'transaction'])
@pytest.mark.parametrize('damage', ['alias', 'redirect', *SUFFIXES],
                         ids=['alias', 'redirect', 'main', 'wal', 'shm'])
def test_fresh_processing_checks_precede_connect(database, restricted, monkeypatch, mode,
                                                 operation, damage):
    with residence(database) as owner, ExitStack() as entry:
        if mode == 'nested':
            outer = entry.enter_context(database.read(connections=owner))
            assert count(outer) == 3
        elif mode == 'exclusive':
            entry.enter_context(database.exclusive_lifecycle(database.path))

        opened = native_opens(database, monkeypatch)
        access = getattr(database, operation)
        with ExitStack() as repair:
            if damage == 'alias':
                alias = database.path.with_suffix('.alias')
                os.link(database.path, alias)
                repair.callback(alias.unlink)
                assert alias.samefile(database.path)
            elif damage == 'redirect':
                other = initialize(database.path.with_suffix('.other'))
                repair.enter_context(monkeypatch.context()).setattr(database, 'path', other.path)
            else:
                path = Path(str(database.path) + damage)
                if damage and not path.exists():
                    path.touch()
                repair.callback(files.apply_private_file_security, path)
                _grant(path)
                assert _try(restricted, lambda: _access(path)) == 0

            with pytest.raises(SQLiteConfigurationError):
                with access(connections=owner) as db:
                    if operation == 'transaction':
                        db.execute('INSERT INTO sample VALUES (4)')
                    else:
                        count(db)
            assert not opened
            if damage in SUFFIXES:
                assert _try(restricted, lambda: _access(path)) == 0

        with access(connections=owner) as db:
            assert count(db) == 3
            if operation == 'transaction':
                db.execute('INSERT INTO sample VALUES (4)')
        assert len(opened) == 1 and opened[0]._tracking_closed == (mode != 'cold')
        if mode == 'nested':
            assert count(outer) == (4 if operation == 'transaction' else 3)
    assert database.open_connection_count(database.path) == 0
