"""Shared filesystem checks, regular-file reads and durable folder creation.

Comparison, cleanup and evidence checks use the same path and file identity rules.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import sys
from stat import S_ISDIR, S_ISREG
from typing import TYPE_CHECKING

if sys.platform == "win32":
    import msvcrt

if TYPE_CHECKING:
    from pathlib import Path
    from typing import BinaryIO

__all__ = [
    "check_folders",
    "fsync_file",
    "fsync_folder",
    "hash_stream",
    "open_regular_file",
    "require_separate",
    "windows_open",
]

_HASH_CHUNK = 1024 * 1024

# Win32 values for the delete access probe and opening files without following links.
_GENERIC_READ = 0x8000_0000
_FILE_SHARE_ALL = 0x7  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x0020_0000


def check_folders(folder: Path, *, missing_ok: bool = False, create: bool = False) -> None:
    """Check each component before traversing it.

    Args:
        folder: Absolute folder path, including any ancestors outside a scan root.
        missing_ok: Allow missing backup folders.
        create: Create missing backup folders and flush each new name.

    Raises:
        OSError: If a component is a link, junction, non-folder or inaccessible.
    """
    for path in (*reversed(folder.parents), folder):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if missing_ok:
                return
            if create:
                path.mkdir()
                fsync_folder(path.parent)
                continue
            raise
        if not S_ISDIR(info.st_mode) or path.is_junction():
            raise OSError(f"Expected a folder without links: {path}")


def require_separate(first: Path, second: Path) -> None:
    """Reject overlap even on a case-insensitive volume with case-sensitive paths.

    Args:
        first: A checked root or proposed backup folder.
        second: Another checked root.

    Raises:
        ValueError: If either folder contains the other.
        OSError: If a folder's identity cannot be checked.
    """
    for root, other in ((first, second), (second, first)):
        try:
            identity = root.lstat()
        except FileNotFoundError:
            continue
        path = other.resolve()
        for folder in (path, *path.parents):
            try:
                if os.path.samestat(identity, folder.lstat()):
                    raise ValueError(f"Choose separate folders: {first} and {second}")
            except FileNotFoundError:
                continue


def open_regular_file(path: Path) -> BinaryIO:
    """Open only a regular file, even if another entry takes its place before the open.

    Do not follow a link at the final name. On POSIX, a FIFO swapped in after lstat
    must not block the open before we can check the descriptor.

    Args:
        path: File to copy or verify.

    Returns:
        BinaryIO: The open file.

    Raises:
        OSError: If the file cannot be opened or is no longer a regular file.
    """
    if not S_ISREG(path.lstat().st_mode):
        raise OSError(errno.EINVAL, "expected a regular file", str(path))
    if sys.platform == "win32":
        handle = windows_open(path, _GENERIC_READ)
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except OSError:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
            raise
    else:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(errno.EINVAL, "expected a regular file", str(path))
        return os.fdopen(descriptor, "rb")
    except OSError:
        os.close(descriptor)
        raise


def hash_stream(handle: BinaryIO) -> str:
    """Hash the bytes from the open file without buffering the whole file in memory."""
    digest = hashlib.sha256()
    while chunk := handle.read(_HASH_CHUNK):
        digest.update(chunk)
    return digest.hexdigest()


def fsync_file(path: Path) -> None:
    """Flush a file to disk with `os.fsync`.

    Windows can flush a file only through a handle opened for writing, and it must be opened in
    binary mode: in the default text mode the C runtime cuts a final Ctrl+Z (0x1A) off the file
    when it opens it, which would shorten a backup. Linux and macOS open it read-only, which
    still lets a backup that was copied with its source's read-only mode be flushed.

    Args:
        path: The file to flush.

    Raises:
        OSError: If it cannot be opened or flushed.
    """
    flags = (os.O_RDWR | getattr(os, "O_BINARY", 0)) if os.name == "nt" else os.O_RDONLY
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def fsync_folder(path: Path) -> None:
    """Flush a folder to disk, so that the names created in it last, where the system can.

    Windows cannot open folders for flushing. Some network and FUSE volumes explicitly
    reject directory flushes. Other failures, including a disk error, must reach the caller.

    Args:
        path: The folder to flush.

    Raises:
        OSError: If opening or flushing the folder fails for another reason.
    """
    if os.name == "nt":
        return
    try:
        fsync_file(path)
    except OSError as error:
        if error.errno not in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise


def windows_open(path: Path, access: int) -> int:
    """Open the entry itself, sharing all access, for a delete access probe or a read.

    Args:
        path: The file to open.
        access: DELETE to check for a lock, or GENERIC_READ to verify the contents.

    Returns:
        int: A Windows handle that the caller must close.

    Raises:
        OSError: If the entry cannot be opened with the requested access.
        NotImplementedError: If called outside Windows.
    """
    if sys.platform != "win32":
        raise NotImplementedError("Windows file handles require Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,  # file name
        ctypes.c_uint32,  # desired access
        ctypes.c_uint32,  # share mode
        ctypes.c_void_p,  # security attributes
        ctypes.c_uint32,  # creation disposition
        ctypes.c_uint32,  # flags and attributes
        ctypes.c_void_p,  # template file
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    handle = kernel32.CreateFileW(
        str(path),
        access,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == ctypes.c_void_p(-1).value:  # INVALID_HANDLE_VALUE
        raise ctypes.WinError(ctypes.get_last_error())
    return int(handle)
