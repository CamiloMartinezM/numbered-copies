"""Shared filesystem checks, regular-file reads and durable file and folder creation.

Comparison, cleanup, folder merging and evidence checks share path and file identity rules.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import sys
from dataclasses import dataclass
from stat import S_ISDIR, S_ISREG
from typing import TYPE_CHECKING

if sys.platform == "win32":
    import msvcrt

if TYPE_CHECKING:
    from pathlib import Path
    from typing import BinaryIO

__all__ = [
    "FileState",
    "TrustFromError",
    "check_folders",
    "check_trusted_tree",
    "digest_matches",
    "folder_identity",
    "fsync_folder",
    "hash_stream",
    "open_regular_file",
    "read_file",
    "require_separate",
    "require_single_link",
    "windows_open",
    "write_new_file",
]

_HASH_CHUNK = 1024 * 1024

# Win32 values for the delete access probe and opening files without following links.
_GENERIC_READ = 0x8000_0000
_FILE_SHARE_ALL = 0x7  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x0020_0000


@dataclass(frozen=True)
class FileState:
    """The original file identity and the bytes to preserve."""

    identity: tuple[int, int]
    size: int
    mtime_ns: int
    sha256: str


class TrustFromError(ValueError):
    """The trusted tree cannot be verified as separate from the scan or backup."""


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


def folder_identity(folder: Path) -> tuple[int, int] | None:
    """Read the identity of an ordinary folder without following the final link.

    Args:
        folder: Scan root to identify for cleanup.

    Returns:
        The device and inode (file ID on Windows), or None if either is zero,
        the lookup fails or the entry is not an ordinary folder.
    """
    try:
        info = folder.lstat()
        if not S_ISDIR(info.st_mode) or folder.is_junction():
            return None
    except OSError:
        return None
    if not info.st_dev or not info.st_ino:
        return None
    return info.st_dev, info.st_ino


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


def require_single_link(path: Path) -> None:
    """Require a regular file with exactly one hard link across the filesystem.

    Args:
        path: A file about to move or just moved.

    Raises:
        OSError: If the file is special or the filesystem cannot confirm a single link.
    """
    info = path.lstat()
    if not S_ISREG(info.st_mode):
        raise OSError(f"Expected a regular file: {path}")
    if info.st_nlink != 1:
        raise OSError(f"Expected one hard link, found {info.st_nlink}: {path}")


def check_trusted_tree(root: Path, trust_from: Path, backup_dir: Path | None = None) -> Path:
    """Keep the trusted tree separate from the scan and any proposed backup.

    Args:
        root: Scanned folder.
        trust_from: Independent folder of intended versions.
        backup_dir: Proposed backup folder, if known.

    Returns:
        Path: The absolute trusted path, so later reads use the tree checked here.

    Raises:
        TrustFromError: If roots overlap or a path is linked or inaccessible.
    """
    try:
        trust_from = trust_from.absolute()
        check_folders(root)
        check_folders(trust_from)
        require_separate(root, trust_from)
        if backup_dir is not None:
            check_folders(backup_dir, missing_ok=True)
            require_separate(backup_dir, trust_from)
    except (OSError, RuntimeError, ValueError) as error:
        raise TrustFromError(f"Cannot use --trust-from {trust_from}: {error}") from error
    return trust_from


def open_regular_file(path: Path) -> BinaryIO:
    """Open a regular file and verify that it is the entry inspected before the open.

    Do not follow a link at the final name. On POSIX, a FIFO swapped in after lstat
    must not block the open before we can check the descriptor.

    Args:
        path: File to copy or verify.

    Returns:
        BinaryIO: The open file.

    Raises:
        OSError: If the file cannot be opened, is not regular or was replaced.
    """
    entry = path.lstat()
    if not S_ISREG(entry.st_mode):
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
        opened = os.fstat(descriptor)
        if not S_ISREG(opened.st_mode):
            raise OSError(errno.EINVAL, "expected a regular file", str(path))
        if not os.path.samestat(entry, opened):
            raise OSError(f"File replaced while opening: {path}")
        return os.fdopen(descriptor, "rb")
    except OSError:
        os.close(descriptor)
        raise


def read_file(path: Path) -> FileState:
    """Hash a single regular file and bind the result to its name and open handle.

    Args:
        path: File below a checked folder.

    Returns:
        FileState: Stable identity, size, time and SHA-256.

    Raises:
        OSError: If the file is linked, special, unreadable or changed.
    """
    info = path.lstat()
    if not S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError(f"Expected a regular file without links: {path}")
    with open_regular_file(path) as handle:
        before = os.fstat(handle.fileno())
        digest = hash_stream(handle)
        after = os.fstat(handle.fileno())
    for check in (before, after, path.lstat()):
        if (
            not os.path.samestat(info, check)
            or check.st_nlink != 1
            or check.st_size != info.st_size
            or check.st_mtime_ns != info.st_mtime_ns
        ):
            raise OSError(f"File changed while reading: {path}")
    return FileState((info.st_dev, info.st_ino), info.st_size, info.st_mtime_ns, digest)


def hash_stream(handle: BinaryIO) -> str:
    """Hash the bytes from the open file without buffering the whole file in memory."""
    digest = hashlib.sha256()
    while chunk := handle.read(_HASH_CHUNK):
        digest.update(chunk)
    return digest.hexdigest()


def digest_matches(path: Path, size: int, sha256: str | None) -> bool:
    """Verify the reviewed bytes and probe one byte beyond them for growth.

    Args:
        path: Saved file to check.
        size: Reviewed length in bytes.
        sha256: Expected digest.

    Returns:
        True only if both the length and the full digest match.

    Raises:
        OSError: If the regular file cannot be opened or read.
    """
    digest = hashlib.sha256()
    remaining = size
    with open_regular_file(path) as handle:
        while remaining > 0 and (chunk := handle.read(min(remaining, _HASH_CHUNK))):
            digest.update(chunk)
            remaining -= len(chunk)
        return remaining == 0 and not handle.read(1) and digest.hexdigest() == sha256


def write_new_file(path: Path, contents: bytes) -> None:
    """Create a file exclusively and flush its contents before flushing its parent folder.

    Args:
        path: New file in a checked folder.
        contents: Exact bytes to write.

    Raises:
        OSError: If the name is taken or creation, writing or flushing fails.
    """
    with path.open("xb") as handle:
        handle.write(contents)
        handle.flush()
        os.fsync(handle.fileno())
    fsync_folder(path.parent)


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
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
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
