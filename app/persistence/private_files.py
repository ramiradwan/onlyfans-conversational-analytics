"""Fail-closed private-file security and durable atomic publication helpers."""

from __future__ import annotations

import ctypes
import hashlib
import os
import stat
from pathlib import Path


class PrivateFileSecurityError(RuntimeError):
    """Raised when owner-only file security cannot be established or verified."""


def reject_path_aliases(path: str | Path) -> Path:
    candidate = Path(path).expanduser()
    if ".." in candidate.parts:
        raise PrivateFileSecurityError("parent path aliases are not allowed")
    absolute = Path(os.path.abspath(os.fspath(candidate)))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current /= part
        try:
            metadata = os.lstat(current)
        except FileNotFoundError:
            break
        attributes = int(getattr(metadata, "st_file_attributes", 0))
        reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        if stat.S_ISLNK(metadata.st_mode) or attributes & reparse_flag:
            raise PrivateFileSecurityError("links and reparse points are not allowed")
    return absolute


def apply_private_file_security(
    path: str | Path, *, platform_name: str | None = None
) -> None:
    target = Path(path)
    selected = os.name if platform_name is None else platform_name
    try:
        if selected == "nt":
            # A read connection must verify current permissions, not rewrite an
            # already-private DACL. Recheck on every call; never cache this fact.
            if not _windows_acl_is_owner_only(target):
                _set_windows_owner_only_acl(target)
                if not _windows_acl_is_owner_only(target):
                    raise OSError("owner-only DACL verification failed")
        else:
            os.chmod(target, 0o600)
            if stat.S_IMODE(target.stat().st_mode) != 0o600:
                raise OSError("owner-only mode verification failed")
    except OSError as error:
        raise PrivateFileSecurityError(
            "private file security could not be established"
        ) from error


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def apply_private_directory_security(
    path: str | Path, *, repair_permissions: bool = True
) -> None:
    """Protect an owned directory, or verify it without changing descendants' access."""
    target = reject_path_aliases(path)
    if not target.is_dir():
        raise PrivateFileSecurityError("private directory is missing")
    if os.name == "nt":
        if repair_permissions:
            apply_private_file_security(target)
        else:
            try:
                if not _windows_acl_is_owner_only(target):
                    raise OSError("read-only private directory verification failed")
            except OSError as error:
                raise PrivateFileSecurityError("private directory security failed") from error
    else:
        try:
            if repair_permissions:
                os.chmod(target, 0o700)
            if stat.S_IMODE(target.stat().st_mode) != 0o700:
                raise OSError("owner-only directory verification failed")
        except OSError as error:
            raise PrivateFileSecurityError("private directory security failed") from error


def sync_file(path: str | Path) -> None:
    with open(path, "r+b") as handle:
        os.fsync(handle.fileno())


def sync_directory(path: str | Path) -> None:
    """Flush directory metadata after an atomic publication.

    CPython on Windows does not expose ``O_DIRECTORY`` or a supported directory
    handle ``fsync`` equivalent. Files are still flushed before atomic replace.
    Retention policy is intentionally owned by the recovery publication and
    runtime-maintenance layers rather than this generic durability primitive.
    """

    directory_flag = getattr(os, "O_DIRECTORY", None)
    if directory_flag is not None:
        descriptor = os.open(path, os.O_RDONLY | directory_flag)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _sid_string(sid: object, advapi32: object, kernel32: object) -> str:
    import ctypes

    convert = advapi32.ConvertSidToStringSidW
    convert.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    convert.restype = ctypes.c_int
    value = ctypes.c_wchar_p()
    if not convert(sid, ctypes.byref(value)):
        raise ctypes.WinError(ctypes.get_last_error())
    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p
    try:
        return str(value.value)
    finally:
        local_free(ctypes.cast(value, ctypes.c_void_p))


def _windows_user_sid(advapi32: object, kernel32: object) -> str:
    """Read TokenUser, never the elevated token's Administrators default owner."""
    import ctypes

    kernel32.GetCurrentThread.restype = ctypes.c_void_p
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    advapi32.OpenThreadToken.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.OpenThreadToken.restype = ctypes.c_int
    advapi32.OpenProcessToken.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.OpenProcessToken.restype = ctypes.c_int
    advapi32.GetTokenInformation.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    advapi32.GetTokenInformation.restype = ctypes.c_int
    token = ctypes.c_void_p()
    if not advapi32.OpenThreadToken(kernel32.GetCurrentThread(), 0x0008, True,
                                    ctypes.byref(token)):
        error = ctypes.get_last_error()
        if error != 1008:  # ERROR_NO_TOKEN; do not ignore an inaccessible token.
            raise ctypes.WinError(error)
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008,
                                         ctypes.byref(token)):
            raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = ctypes.c_uint32()
        advapi32.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if ctypes.get_last_error() != 122 or not 0 < size.value <= 65536:
            raise OSError("TokenUser size could not be read")
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, 1, buffer, size.value,
                                            ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        # TOKEN_USER starts with SID_AND_ATTRIBUTES.Sid.
        return _sid_string(ctypes.c_void_p.from_buffer(buffer), advapi32, kernel32)
    finally:
        if not kernel32.CloseHandle(token):
            raise ctypes.WinError(ctypes.get_last_error())


def _windows_private_descriptor(advapi: object, user_sid: str) -> ctypes.c_void_p:
    """Allocate the owner-only descriptor. Its caller releases it with LocalFree."""
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
                        ctypes.POINTER(ctypes.c_uint32)]
    convert.restype = ctypes.c_int
    descriptor = ctypes.c_void_p()
    if not convert(f"O:{user_sid}D:P(A;;FA;;;{user_sid})", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return descriptor


class _WindowsSecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("descriptor", ctypes.c_void_p),
        ("inherit_handle", ctypes.c_int),
    ]


def create_private_windows_wal_files(database: Path) -> None:
    """Create missing sidecars with their final DACL before SQLite opens the WAL."""
    from ctypes import wintypes

    # An interruption after creating SHM alone is safe for a closed database.
    # A retained WAL, in contrast, must already have its shared-memory index.
    missing = []
    for suffix in ("-shm", "-wal"):
        path = database.with_name(database.name + suffix)
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            missing.append(path)
        else:
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise PrivateFileSecurityError("private SQLite sidecar must be a regular file")
    if not missing:
        return

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       ctypes.POINTER(_WindowsSecurityAttributes), wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    try:
        descriptor = _windows_private_descriptor(advapi, _windows_user_sid(advapi, kernel))
        try:
            attributes = _WindowsSecurityAttributes(ctypes.sizeof(_WindowsSecurityAttributes), descriptor, False)
            for path in missing:
                # GENERIC_WRITE, share read/write/delete, CREATE_NEW, FILE_ATTRIBUTE_NORMAL.
                # Never replace or truncate an existing SQLite file.
                handle = create(str(path), 0x40000000, 1 | 2 | 4, ctypes.byref(attributes), 1, 0x80, None)
                if handle == wintypes.HANDLE(-1).value:
                    error = ctypes.get_last_error()
                    if error == 80:  # ERROR_FILE_EXISTS
                        continue
                    raise ctypes.WinError(error)
                if not kernel.CloseHandle(handle):
                    raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.LocalFree(descriptor)
    except OSError as error:
        raise PrivateFileSecurityError("private SQLite sidecars could not be created") from error


def _set_windows_owner_only_acl(path: Path) -> None:
    import ctypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p
    get_security = advapi32.GetNamedSecurityInfoW
    get_security.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_int,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    get_security.restype = ctypes.c_uint32
    owner = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    result = get_security(
        str(path),
        1,
        0x00000001,
        ctypes.byref(owner),
        None,
        None,
        None,
        ctypes.byref(descriptor),
    )
    if result:
        raise ctypes.WinError(result)
    try:
        owner_sid = _sid_string(owner, advapi32, kernel32)
    finally:
        local_free(descriptor)

    user_sid = _windows_user_sid(advapi32, kernel32)
    if owner_sid not in (user_sid, "S-1-5-32-544"):
        raise OSError("private object belongs to another Windows owner")

    get_dacl = advapi32.GetSecurityDescriptorDacl
    get_dacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_int),
    ]
    get_dacl.restype = ctypes.c_int
    get_owner = advapi32.GetSecurityDescriptorOwner
    get_owner.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
                         ctypes.POINTER(ctypes.c_int)]
    get_owner.restype = ctypes.c_int
    set_security = advapi32.SetNamedSecurityInfoW
    set_security.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_int,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    set_security.restype = ctypes.c_uint32
    private_descriptor = _windows_private_descriptor(advapi32, user_sid)
    try:
        present = ctypes.c_int()
        defaulted = ctypes.c_int()
        dacl = ctypes.c_void_p()
        if not get_dacl(
            private_descriptor,
            ctypes.byref(present),
            ctypes.byref(dacl),
            ctypes.byref(defaulted),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not present.value or not dacl.value:
            raise OSError("private DACL was not created")
        user_owner = ctypes.c_void_p()
        if not get_owner(private_descriptor, ctypes.byref(user_owner),
                         ctypes.byref(defaulted)):
            raise ctypes.WinError(ctypes.get_last_error())
        result = set_security(
            str(path),
            1,
            (0x00000001 if owner_sid != user_sid else 0) | 0x00000004 | 0x80000000,
            user_owner if owner_sid != user_sid else None,
            None,
            dacl,
            None,
        )
        if result:
            raise ctypes.WinError(result)
    finally:
        local_free(private_descriptor)


def _windows_acl_is_owner_only(path: Path, *, handle=None) -> bool:
    import ctypes

    class Acl(ctypes.Structure):
        _fields_ = [
            ("AclRevision", ctypes.c_ubyte),
            ("Sbz1", ctypes.c_ubyte),
            ("AclSize", ctypes.c_ushort),
            ("AceCount", ctypes.c_ushort),
            ("Sbz2", ctypes.c_ushort),
        ]

    class AceHeader(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", ctypes.c_ushort),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p
    get_security = advapi32.GetNamedSecurityInfoW if handle is None else advapi32.GetSecurityInfo
    get_security.argtypes = [
        ctypes.c_wchar_p if handle is None else ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    get_security.restype = ctypes.c_uint32
    get_control = advapi32.GetSecurityDescriptorControl
    get_control.restype = ctypes.c_int
    get_ace = advapi32.GetAce
    get_ace.restype = ctypes.c_int
    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    result = get_security(
        str(path) if handle is None else handle,
        1,
        0x00000001 | 0x00000004,
        ctypes.byref(owner),
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(descriptor),
    )
    if result:
        raise ctypes.WinError(result)
    try:
        control = ctypes.c_ushort()
        revision = ctypes.c_uint32()
        if not get_control(descriptor, ctypes.byref(control), ctypes.byref(revision)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not dacl.value or not control.value & 0x1000:
            return False
        acl = Acl.from_address(dacl.value)
        if acl.AceCount != 1:
            return False
        ace = ctypes.c_void_p()
        if not get_ace(dacl, 0, ctypes.byref(ace)):
            raise ctypes.WinError(ctypes.get_last_error())
        header = AceHeader.from_address(ace.value)
        mask = ctypes.c_uint32.from_address(ace.value + 4).value
        ace_sid = ctypes.c_void_p(ace.value + 8)
        return bool(
            header.AceType == 0
            and mask & 0x001F01FF == 0x001F01FF
            and _sid_string(ace_sid, advapi32, kernel32)
            == _sid_string(owner, advapi32, kernel32)
            == _windows_user_sid(advapi32, kernel32)
        )
    finally:
        local_free(descriptor)



def private_file_identity(path: str | Path, *, missing_ok: bool = False,
                          repair_permissions: bool = True, require_single_link: bool = False) -> tuple[int, int] | None:
    """Observe current owner-only permissions and identity on the same open file.

    Each call opens the path anew. No handle or authorization result is cached.
    The caller must make a new observation at its final currentness boundary.
    """
    target = Path(path)
    try:
        if os.name == 'nt':
            first = _windows_private_file_observation(target, missing_ok=missing_ok, require_single_link=require_single_link)
            if first is None:
                return None
            identity, private = first
            if not private:
                if not repair_permissions:
                    raise OSError('private DACL verification failed; read-only inspection cannot repair it')
                # Keep the established repair path; re-open and independently
                # verify both security and identity afterward. Replacement or a
                # failed repair cannot inherit the first observation.
                _set_windows_owner_only_acl(target)
                checked = _windows_private_file_observation(target, require_single_link=require_single_link)
                if checked != (identity, True):
                    raise OSError('file changed or private DACL repair not verified')
            return identity
        # Linux O_PATH is a metadata-only descriptor. Closing an ordinary
        # descriptor releases this process's POSIX locks on the inode,
        # including SQLite's byte-range and WAL shared-memory locks. O_PATH
        # neither acquires nor releases those locks.
        metadata_only = hasattr(os, 'O_PATH')
        flags = (os.O_PATH if metadata_only else os.O_RDONLY) | getattr(os, 'O_NOFOLLOW', 0)
        try:
            handle = os.open(target, flags)
        except FileNotFoundError:
            if missing_ok:
                return None
            raise
        try:
            metadata = os.fstat(handle)
            if not stat.S_ISREG(metadata.st_mode):
                raise OSError('private file must be a regular file')
            if require_single_link and metadata.st_nlink != 1:
                raise OSError('Multiple names for private file')
            # Unlike O_RDONLY, O_PATH does not require access to file data.
            # Do not let a foreign-owned 0600 inode pass as our private file.
            if metadata_only and metadata.st_uid != os.geteuid():
                raise OSError('private file owner verification failed')
            if repair_permissions and stat.S_IMODE(metadata.st_mode) != 0o600:
                if metadata_only:
                    # fchmod rejects O_PATH. The procfs descriptor link
                    # addresses the same inode, not the replaceable filename.
                    # Missing procfs or a failed repair must fail closed.
                    os.chmod(f'/proc/self/fd/{handle}', 0o600)
                else:
                    os.fchmod(handle, 0o600)
            metadata = os.fstat(handle)
            if metadata_only and metadata.st_uid != os.geteuid():
                raise OSError('private file owner verification failed')
            if stat.S_IMODE(metadata.st_mode) != 0o600:
                raise OSError('owner-only mode verification failed')
            return int(metadata.st_dev), int(metadata.st_ino)
        finally:
            os.close(handle)
    except OSError as error:
        raise PrivateFileSecurityError('private file identity/security could not be verified') from error


# Fixed ABI layouts: do not create a new cached pointer type per observation.
class _WindowsFileTime(ctypes.Structure):
    _fields_ = [('low', ctypes.c_uint32), ('high', ctypes.c_uint32)]

class _WindowsFileInformation(ctypes.Structure):
    _fields_ = [('attributes', ctypes.c_uint32), ('creation', _WindowsFileTime),
                ('access', _WindowsFileTime), ('write', _WindowsFileTime),
                ('volume', ctypes.c_uint32), ('size_high', ctypes.c_uint32),
                ('size_low', ctypes.c_uint32), ('links', ctypes.c_uint32),
                ('index_high', ctypes.c_uint32), ('index_low', ctypes.c_uint32)]


def _windows_private_file_observation(path: Path, *, missing_ok: bool = False, require_single_link: bool = False):
    import ctypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                       ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    create.restype = ctypes.c_void_p
    close = kernel.CloseHandle
    close.argtypes = [ctypes.c_void_p]; close.restype = ctypes.c_int
    info = kernel.GetFileInformationByHandle
    info.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WindowsFileInformation)]
    info.restype = ctypes.c_int
    # READ_CONTROL | FILE_READ_ATTRIBUTES; share read/write/delete; OPEN_EXISTING.
    # OPEN_REPARSE_POINT prevents following a changed final path component. No
    # backup privilege, file creation, priority boost or cache hint is requested.
    handle = create(str(path), 0x00020000 | 0x0080, 1 | 2 | 4,
                    None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if missing_ok and error in (2, 3):
            return None
        raise ctypes.WinError(error)
    try:
        metadata = _WindowsFileInformation()
        if not info(handle, ctypes.byref(metadata)):
            raise ctypes.WinError(ctypes.get_last_error())
        if metadata.attributes & (0x400 | 0x10):
            raise OSError('private file cannot be a reparse point or directory')
        identity = (int(metadata.volume), (int(metadata.index_high) << 32) | int(metadata.index_low))
        if require_single_link and metadata.links != 1:
            raise OSError('Multiple names for private file')
        return identity, _windows_acl_is_owner_only(path, handle=handle)
    finally:
        if not close(handle):
            raise ctypes.WinError(ctypes.get_last_error())
