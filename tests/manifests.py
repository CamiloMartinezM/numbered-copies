"""Exercise the initial recovery record through the three commands that write it."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from numbered_copies import cleanup, fileops
from tests.helpers import before_first_call

FAILURES = ["occupied", "write", "flush", "fsync", "folder"]


def check_failure(
    trees: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    apply: Callable[[], int],
) -> None:
    """Interrupt the initial recovery record after preflight and check both live trees.

    Args:
        trees: The two disposable trees and the proposed backup folder.
        monkeypatch: Fixture for injecting the failure.
        failure: Which step of the manifest write to interrupt.
        apply: Run the confirmed command and return its exit code.
    """
    first, second, backup = trees
    backup.mkdir()
    manifest = backup / "manifest.json"
    real_open = Path.open

    def contents() -> dict[Path, bytes | None]:
        """Capture names, empty folders and file bytes on both sides."""
        return {
            p: p.read_bytes() if p.is_file() else None
            for root in (first, second)
            for p in root.rglob("*")
        }

    def fail() -> None:
        """Simulate a disk error."""
        raise OSError(f"manifest {failure} failed")

    def open_file(path: Path, *args: Any, **kwargs: Any) -> Any:
        """Race the real open or fail an operation on the newly created file."""
        if path != manifest:
            return real_open(path, *args, **kwargs)
        if failure == "occupied":
            with real_open(path, "xb") as other:
                other.write(b"other run")
            return real_open(path, *args, **kwargs)
        handle = real_open(path, *args, **kwargs)
        before_first_call(monkeypatch, handle, failure, fail)
        return handle

    before = contents()
    with monkeypatch.context() as patch:
        if failure == "folder":
            before_first_call(patch, fileops, "fsync_folder", fail)
        elif failure == "fsync":
            before_first_call(patch, os, "fsync", fail)
        else:
            patch.setattr(Path, "open", open_file)
        assert apply() == 3
    assert contents() == before
    assert list(backup.iterdir()) == [manifest]
    if failure == "occupied":
        assert manifest.read_bytes() == b"other run"


def observe_writes(monkeypatch: pytest.MonkeyPatch, backup: Path) -> list[bytes | Path]:
    """Record the bytes at file sync, the parent folder flush and each snapshot target.

    Args:
        monkeypatch: Fixture for observing real writes.
        backup: Proposed backup folder, created here so its creation needs no flush.

    Returns:
        The observed events in order.
    """
    backup.mkdir()
    events: list[bytes | Path] = []
    manifest = backup / "manifest.json"
    sync = os.fsync
    flush = fileops.fsync_folder
    copy = cleanup.copy_verified

    def sync_file(descriptor: int) -> None:
        """Check which bytes reached the manifest before its descriptor was synced."""
        if os.path.samestat(os.fstat(descriptor), manifest.stat()):
            events.append(manifest.read_bytes())
        sync(descriptor)

    def flush_folder(folder: Path) -> None:
        """Note the folder flushed while the manifest is the only backup entry."""
        if list(backup.iterdir()) == [manifest]:
            events.append(folder)
        flush(folder)

    def snapshot(
        source: Path, target: Path, sha256: str | None, *, expected_size: int | None = None
    ) -> bool:
        """Record the destination before copying for real."""
        events.append(target)
        return copy(source, target, sha256, expected_size=expected_size)

    monkeypatch.setattr(os, "fsync", sync_file)
    monkeypatch.setattr(fileops, "fsync_folder", flush_folder)
    monkeypatch.setattr(cleanup, "copy_verified", snapshot)
    return events
