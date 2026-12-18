"""Plan and apply one local merge of a numbered folder into its plain sibling."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from unicodedata import normalize

from numbered_copies import cleanup, fileops
from numbered_copies.copies import copy_suffix, group_key, parse_copy_name, plain_folder_name

__all__ = ["MergePlan", "apply_merge", "plan_merge"]


@dataclass(frozen=True)
class _File:
    """The original file identity and the bytes to preserve."""

    identity: tuple[int, int]
    size: int
    mtime_ns: int
    sha256: str


@dataclass
class _Folder:
    """Keep exact child spellings even on systems where Path ignores case."""

    identity: tuple[int, int]
    dirs: set[str]
    files: dict[str, _File]


@dataclass(frozen=True)
class MergePlan:
    """Both complete trees and the ordered changes shown for confirmation."""

    source: Path
    destination: Path
    folders: dict[Path, _Folder]
    create: list[Path]
    moves: dict[Path, Path]
    remove: list[Path]


def plan_merge(source: Path, backup: Path | None = None) -> MergePlan:
    """Find the exact sibling and reserve all original names before numbering collisions.

    Args:
        source: Absolute path of the selected numbered folder.
        backup: Optional recovery folder, required by the command for apply.

    Returns:
        MergePlan: All changes, including empty folders.

    Raises:
        ValueError: If the roots or the resulting names are ambiguous.
        OSError: If a tree is unsafe, incomplete or cannot be changed.
        CleanupRefusedError: If the backup location is unsuitable.
    """
    plain = plain_folder_name(source.name)
    if not plain or plain in {".", ".."} or plain_folder_name(plain) is not None:
        raise ValueError(f"Expected a numbered folder with a plain sibling: {source}")
    destination = source.with_name(plain)
    _check_roots(source, destination)
    if backup is not None:
        _check_backup(source, destination, backup)

    folders = _read_trees(source, destination)
    create: list[Path] = []
    moves: dict[Path, Path] = {}
    remove: list[Path] = []
    if reason := cleanup.move_blocker(source.parent, []):
        raise OSError(f"{source}: {reason}")
    for folder, incoming in folders.items():
        if not folder.is_relative_to(source):
            continue
        remove.append(folder)
        target = destination / folder.relative_to(source)
        existing = folders.get(target)
        if existing is None:
            _require_free(target)
            create.append(target)
        elif reason := cleanup.move_blocker(target, []):
            raise OSError(f"{target}: {reason}")
        if reason := cleanup.move_blocker(folder, [folder / n for n in incoming.files]):
            raise OSError(f"{folder}: {reason}")
        for old, new in _merge_names(target, incoming, existing).items():
            _require_free(target / new)
            moves[folder / old] = target / new
    return MergePlan(source, destination, folders, create, moves, remove[::-1])


def apply_merge(plan: MergePlan, backup: Path) -> None:
    """Save both trees, repeat the preview and make only exclusive changes.

    Args:
        plan: The reviewed merge.
        backup: Empty or missing recovery folder outside both trees.

    Raises:
        OSError: If files changed or a backup, flush or move failed.
        ValueError: If the plan became unsafe.
        CleanupRefusedError: If the backup location is unsuitable.
    """
    _check_roots(plan.source, plan.destination)
    _check_backup(plan.source, plan.destination, backup)
    _save_recovery(plan, backup)
    current = plan_merge(plan.source)
    if current != plan:
        raise OSError("The folders changed after preview. Review the merge again.")

    # Track expected names in the fresh scan. The reviewed plan stays intact.
    folders = current.folders
    for path in plan.create:
        _check_folder(path.parent, folders)
        path.mkdir()
        fileops.fsync_folder(path.parent)
        folders[path.parent].dirs.add(path.name)
        folders[path] = _Folder(_identity(path.lstat()), set(), {})
        _check_folder(path.parent, folders)
        _check_folder(path, folders)
    for old, new in plan.moves.items():
        _move(old, new, folders)

    _check_roots(plan.source, plan.destination)
    for path in plan.remove:
        _check_folder(path, folders)
        path.rmdir()
        fileops.fsync_folder(path.parent)
        del folders[path]
        if path != plan.source:
            folders[path.parent].dirs.remove(path.name)
        _require_free(path)
    if _read_trees(plan.destination) != folders:
        raise OSError(f"The merged folder differs from the plan: {plan.destination}")
    # Verifying a large tree can give another writer time to recreate the source.
    _require_free(plan.source)


def _key(name: str) -> str:
    """Reject alternate case and canonical Unicode spellings even on a sensitive volume."""
    return normalize("NFC", group_key(name))


def _check_roots(source: Path, destination: Path) -> None:
    """Require one exact spelling of each sibling before traversing either tree.

    Args:
        source: The selected numbered folder.
        destination: Its expected plain sibling.

    Raises:
        ValueError: If a name is missing or ambiguous or the roots overlap.
        OSError: If a root is linked or inaccessible.
    """
    fileops.check_folders(source.parent)
    names = [entry.name for entry in source.parent.iterdir()]
    for root in (source, destination):
        if [n for n in names if _key(n) == _key(root.name)] != [root.name]:
            raise ValueError(f"Expected one exact folder named {root}")
        fileops.check_folders(root)
    fileops.require_separate(source, destination)


def _check_backup(source: Path, destination: Path, backup: Path) -> None:
    """Check all ancestors and both trees before reserving any recovery path.

    Args:
        source: The selected numbered folder.
        destination: Its plain sibling.
        backup: Absolute path of the proposed recovery folder.

    Raises:
        ValueError: If the paths overlap or the backup path contains '..'.
        OSError: If a folder is linked or inaccessible.
        CleanupRefusedError: If the backup location is unsuitable.
    """
    if ".." in backup.parts:
        raise ValueError(f"Expected an absolute backup path without '..': {backup}")
    fileops.check_folders(backup, missing_ok=True)
    for root in (source, destination):
        fileops.require_separate(root, backup)
    cleanup.check_backup_dir(source, backup)


def _identity(info: os.stat_result) -> tuple[int, int]:
    """Identify an entry independently of its name."""
    return info.st_dev, info.st_ino


def _read_trees(*roots: Path) -> dict[Path, _Folder]:
    """Read complete trees in parent-first order without following links.

    Args:
        *roots: The siblings before the merge or the destination afterwards.

    Returns:
        dict[Path, _Folder]: Every folder and its immediate entries.

    Raises:
        OSError: If a path is linked, repeated, unreadable or on another device.
    """
    fileops.check_folders(roots[0].parent)
    device = roots[0].parent.lstat().st_dev
    seen = set()
    folders = {}
    pending = list(reversed(roots))
    while pending:
        path = pending.pop()
        fileops.check_folders(path)
        identity = _identity(path.lstat())
        if identity[0] != device or identity in seen:
            raise OSError(f"Repeated folder or different filesystem: {path}")
        seen.add(identity)
        folder = _Folder(identity, set(), {})
        folders[path] = folder
        names = sorted(p.name for p in path.iterdir())
        if len({_key(n) for n in names}) != len(names):
            raise OSError(f"Ambiguous names in {path}")
        for name in names:
            entry = path / name
            info = entry.lstat()
            if info.st_dev != device:
                raise OSError(f"Different filesystem: {entry}")
            if S_ISDIR(info.st_mode) and not entry.is_junction():
                folder.dirs.add(name)
            else:
                file = _read_file(entry)
                if file.identity[0] != device or file.identity in seen:
                    raise OSError(f"Repeated file or different filesystem: {entry}")
                seen.add(file.identity)
                folder.files[name] = file
        pending.extend(path / name for name in sorted(folder.dirs, reverse=True))
    return folders


def _read_file(path: Path) -> _File:
    """Hash a single regular file and bind the result to its name and open handle.

    Args:
        path: File below a checked folder.

    Returns:
        _File: Stable identity, size, time and SHA-256.

    Raises:
        OSError: If the file is linked, special, unreadable or changed.
    """
    info = path.lstat()
    if not S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError(f"Expected a regular file without links: {path}")
    with fileops.open_regular_file(path) as handle:
        before = os.fstat(handle.fileno())
        digest = fileops.hash_stream(handle)
        after = os.fstat(handle.fileno())
    for check in (before, after, path.lstat()):
        if (
            not os.path.samestat(info, check)
            or check.st_nlink != 1
            or check.st_size != info.st_size
            or check.st_mtime_ns != info.st_mtime_ns
        ):
            raise OSError(f"File changed while reading: {path}")
    return _File(_identity(info), info.st_size, info.st_mtime_ns, digest)


def _merge_names(target: Path, incoming: _Folder, existing: _Folder | None) -> dict[str, str]:
    """Reserve literal names and copy slots from both listings before assigning any.

    Args:
        target: Folder that will contain the combined files.
        incoming: Source entries.
        existing: Destination entries, if the folder exists.

    Returns:
        dict[str, str]: Original and final spelling of every incoming file.

    Raises:
        ValueError: If a name is ambiguous or would make an unsafe group.
    """
    dirs = incoming.dirs | (existing.dirs if existing else set())
    kept = existing.files if existing else {}
    files = incoming.files.keys() | kept.keys()
    if conflict := dirs & files:
        raise ValueError(f"File and folder conflict: {target / min(conflict)}")
    slots: dict[str, set[int]] = defaultdict(set)
    for name in sorted(files):
        if parsed := parse_copy_name(name):
            plain, number = parsed
            if number in slots[plain] or (name in incoming.files and name in kept):
                raise ValueError(f"Duplicate copy number: {target / name}")
            slots[plain].add(number)

    # An absent plain name still matters. Taking it can create a nested group.
    reserved = files | dirs | slots.keys()
    keys = {_key(n) for n in reserved}
    if len(keys) != len(reserved):
        raise ValueError(f"Ambiguous spellings in {target}")
    result = {}
    for name in incoming.files:
        new = name
        if name in kept:
            suffix = copy_suffix(name)
            number = 1
            while True:
                new = f"{name.removesuffix(suffix)} ({number}){suffix}"
                if number not in slots[name] and _key(new) not in keys:
                    break
                number += 1
            if parse_copy_name(new) != (name, number):
                raise ValueError(f"Cannot represent a copy of {target / name}")
            slots[name].add(number)
            keys.add(_key(new))
        result[name] = new

    groups = [name for name, nums in slots.items() if name in files or len(nums) > 1]
    group_keys = {_key(name) for name in groups}
    for name in groups:
        if (parsed := parse_copy_name(name)) and _key(parsed[0]) in group_keys:
            raise ValueError(f"Nested groups at {target / name}")
    return result


def _require_free(path: Path) -> None:
    """Catch occupied aliases such as an unlisted Windows short name."""
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError(f"Expected a free path: {path}")


def _save_recovery(plan: MergePlan, backup: Path) -> None:
    """Flush the complete plan, snapshot both trees and recheck all saved bytes.

    Args:
        plan: The original paths, hashes and intended changes.
        backup: Checked recovery folder.

    Raises:
        OSError: If creation, copying, flushing or verification fails.
    """
    snapshots = backup / "files"
    records = []
    for folder, entries in plan.folders.items():
        for name, file in entries.files.items():
            path = folder / name
            records.append(
                {
                    "path": str(path),
                    "to": str(plan.moves.get(path, path)),
                    "backup": str(snapshots / path.relative_to(plan.source.parent)),
                    "sha256": file.sha256,
                }
            )
    recovery = {
        "source": str(plan.source),
        "destination": str(plan.destination),
        "create": list(map(str, plan.create)),
        "files": records,
        "remove": list(map(str, plan.remove)),
    }
    fileops.check_folders(backup, create=True)
    manifest = backup / "manifest.json"
    contents = json.dumps(recovery, indent=2).encode()
    with manifest.open("xb") as handle:
        handle.write(contents)
        handle.flush()
        os.fsync(handle.fileno())
    fileops.fsync_folder(backup)

    snapshots.mkdir()
    fileops.fsync_folder(backup)
    for folder in plan.folders:
        saved = snapshots / folder.relative_to(plan.source.parent)
        fileops.check_folders(saved.parent)
        saved.mkdir()
        fileops.fsync_folder(saved.parent)
    for record in records:
        path, saved = Path(record["path"]), Path(record["backup"])
        fileops.check_folders(path.parent)
        fileops.check_folders(saved.parent)
        if not cleanup.copy_verified(path, saved, record["sha256"]):
            raise OSError(f"Snapshot verification failed: {saved}")
        fileops.fsync_folder(saved.parent)
    for folder, entries in plan.folders.items():
        saved = snapshots / folder.relative_to(plan.source.parent)
        fileops.check_folders(saved)
        if set(os.listdir(saved)) != entries.dirs | entries.files.keys():
            raise OSError(f"Snapshot folder changed: {saved}")
        for name, file in entries.files.items():
            if _read_file(saved / name).sha256 != file.sha256:
                raise OSError(f"Snapshot changed: {saved / name}")
    fileops.check_folders(backup)
    with fileops.open_regular_file(manifest) as handle:
        if handle.read(len(contents) + 1) != contents:
            raise OSError(f"Recovery record changed: {manifest}")


def _check_folder(path: Path, folders: dict[Path, _Folder]) -> None:
    """Check the parent chain, identity and exact expected entries before each change."""
    fileops.check_folders(path)
    expected = folders[path]
    names = expected.dirs | expected.files.keys()
    if _identity(path.lstat()) != expected.identity or set(os.listdir(path)) != names:
        raise OSError(f"Folder changed: {path}")


def _move(old: Path, new: Path, folders: dict[Path, _Folder]) -> None:
    """Verify both sides of an exclusive move and account for the new names.

    Args:
        old: The file to move from the source.
        new: The free destination name.
        folders: The expected state after earlier moves.

    Raises:
        OSError: If the rename fails or a name or file changes unexpectedly.
    """
    source, destination = folders[old.parent], folders[new.parent]
    expected = source.files[old.name]
    plain = new.parent / old.name
    _check_folder(old.parent, folders)
    _check_folder(new.parent, folders)
    if new != plain and _read_file(plain) != destination.files[old.name]:
        raise OSError(f"Destination file changed: {plain}")
    if _read_file(old) != expected:
        raise OSError(f"Source changed: {old}")
    _require_free(new)
    cleanup.rename_without_replacing(old, new)
    destination.files[new.name] = source.files.pop(old.name)
    _check_folder(old.parent, folders)
    _check_folder(new.parent, folders)
    _require_free(old)
    fileops.fsync_folder(old.parent)
    fileops.fsync_folder(new.parent)
    if _read_file(new) != expected:
        raise OSError(f"Moved file changed: {new}")
    if new != plain and _read_file(plain) != destination.files[old.name]:
        raise OSError(f"Destination file changed: {plain}")
