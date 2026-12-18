"""Compare live Markdown notes with their local mirror groups before cleanup.

Only an exact match to an older copy can be a restore candidate. Keep the hashes
and metadata behind that decision so approval never transfers to changed files.
"""

from __future__ import annotations

import json
import os
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import TYPE_CHECKING

from numbered_copies import cleanup
from numbered_copies.copies import (
    CopyFile,
    Group,
    group_key,
    groups_in_folder,
    parse_copy_name,
    read_content,
)
from numbered_copies.rules import Status, evaluate_group

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["Finding", "Restore", "apply_restore", "compare_folders", "plan_restore"]


@dataclass(frozen=True)
class Restore:
    """The reviewed vault file and the exact mirror versions that made it eligible."""

    note: CopyFile
    sha256: str
    group: Group
    hashes: dict[int, str]


@dataclass(frozen=True)
class Finding:
    """One comparison result, with a restore candidate only for a safe possible revert."""

    path: str
    status: str
    detail: str = ""
    candidate: Restore | None = None

    @property
    def incomplete(self) -> bool:
        """Whether a missing observation prevents a safe restore."""
        return self.status in {"incomplete", "unreadable"}


def compare_folders(vault: Path, mirror: Path) -> list[Finding]:
    """Match notes to groups by casefolded relative path, retaining every collision.

    Args:
        vault: Absolute path of the live notes.
        mirror: Absolute path of the local mirror, before cleanup.

    Returns:
        list[Finding]: Comparisons, one-sided paths and any scan failures.

    Raises:
        OSError: If a root is inaccessible or linked.
        ValueError: If the roots overlap or include trash.
    """
    for root in (vault, mirror):
        _check_folders(root)
        if any(part.casefold() == ".trash" for part in root.parts):
            raise ValueError(f"Choose a live folder outside .trash: {root}")
    _require_separate(vault, mirror)

    vault_errors: list[Finding] = []
    mirror_errors: list[Finding] = []
    notes: dict[str, list[str]] = defaultdict(list)
    groups: dict[str, list[Group]] = defaultdict(list)
    singletons: dict[str, list[str]] = defaultdict(list)
    for folder, names in _note_folders(vault, vault_errors):
        for name in names:
            relative = (folder / name).relative_to(vault).as_posix()
            notes[group_key(relative)].append(relative)
    for folder, names in _note_folders(mirror, mirror_errors):
        found, _ = groups_in_folder(folder, names, follow_symlinks=False)
        for group in found:
            groups[group_key(group.relative_to(mirror))].append(group)
        # A lone note under a different spelling of the folder can shadow a group.
        grouped = {copy.path.name for group in found for copy in group.all_copies}
        for name in names - grouped:
            lone = (folder / name).relative_to(mirror)
            singletons[group_key(lone.as_posix())].append(lone.as_posix())
            if parsed := parse_copy_name(name):
                key = group_key(lone.with_name(parsed[0]).as_posix())
                singletons[key].append(lone.as_posix())

    findings = vault_errors + mirror_errors
    for key in sorted(notes.keys() | groups.keys()):
        paths, matches = sorted(notes[key]), groups[key]
        if len(paths) > 1 or len(matches) > 1 or (matches and key in singletons):
            labels = [f"vault/{p}" for p in paths]
            labels.extend(f"mirror/{g.relative_to(mirror)}" for g in matches)
            labels.extend(f"mirror/{p}" for p in singletons[key])
            findings.append(Finding(key, "ambiguous", ", ".join(sorted(labels))))
        elif not paths and vault_errors:
            path = matches[0].relative_to(mirror)
            findings.append(Finding(path, "uncertain", "vault scan incomplete"))
        elif not matches and mirror_errors:
            findings.append(Finding(paths[0], "uncertain", "mirror scan incomplete"))
        elif not paths:
            findings.append(Finding(matches[0].relative_to(mirror), "mirror only"))
        elif not matches:
            findings.append(Finding(paths[0], "no mirror group"))
        else:
            try:
                result = _compare_note(vault, paths[0], matches[0])
            except OSError as error:
                result = Finding(paths[0], "unreadable", str(error))
            findings.append(result)
    return findings


def plan_restore(
    findings: list[Finding], paths: list[str], vault: Path, mirror: Path, backup: Path | None
) -> list[Restore]:
    """Require every selection to name a distinct eligible vault note exactly.

    Args:
        findings: The comparison displayed for review.
        paths: User selections, with native or forward slashes.
        vault: Root of the live notes.
        mirror: Local source of kept copies.
        backup: Optional for preview, required by the command for apply.

    Returns:
        list[Restore]: Only the requested notes, in request order.

    Raises:
        ValueError: If the scan was incomplete, a selection is invalid or roots overlap.
        OSError: If a backup ancestor is linked or inaccessible.
        CleanupRefusedError: If the backup folder is unsuitable.
    """
    if any(f.incomplete for f in findings):
        raise ValueError("Incomplete scan. Check the reported paths first.")
    eligible = {f.path: f.candidate for f in findings if f.candidate}
    plan = []
    for path in paths:
        candidate = eligible.pop(path.replace(os.sep, "/"), None)
        if candidate is None:
            raise ValueError(f"Expected a unique, eligible --restore path as printed: {path!r}")
        plan.append(candidate)
    if backup is not None:
        _check_backup(vault, mirror, backup)
    return plan


def apply_restore(plan: list[Restore], vault: Path, mirror: Path, backup: Path) -> None:
    """Preserve both versions outside the vault before touching any live note.

    Args:
        plan: Selected candidates from `plan_restore`, in review order.
        vault: Absolute path to the live notes.
        mirror: Absolute path of the read-only mirror.
        backup: Empty or missing folder on the vault filesystem, outside both trees.

    Raises:
        ValueError: If the trees overlap or the comparison has changed.
        CleanupRefusedError: If the backup cannot be used.
        OSError: If a file changed or a copy, flush, verification or move failed.
    """
    _check_backup(vault, mirror, backup)
    paths = [item.note.path.relative_to(vault).as_posix() for item in plan]
    records = [
        {
            "path": str(item.note.path),
            "sha256": item.sha256,
            "source": str(item.group.kept.path),
            "source_sha256": item.hashes[item.group.max_number],
            "backup": str(backup / "files" / name),
            "original": str(backup / "originals" / name),
            "staged": str(backup / "staged" / name),
        }
        for item, name in zip(plan, paths, strict=True)
    ]
    _check_folders(backup, create=True)
    manifest = backup / "manifest.json"
    recovery = {"vault": str(vault), "mirror": str(mirror), "plan": records}
    contents = json.dumps(recovery, indent=2).encode()
    with manifest.open("xb") as handle:
        handle.write(contents)
        handle.flush()
        os.fsync(handle.fileno())
    cleanup.fsync_folder(backup)

    for item, record in zip(plan, records, strict=True):
        _check_folders(Path(record["original"]).parent, create=True)
        for file, target, digest in (
            (item.note, Path(record["backup"]), item.sha256),
            (item.group.kept, Path(record["staged"]), record["source_sha256"]),
        ):
            _check_folders(file.path.parent)
            _check_folders(target.parent, create=True)
            if not cleanup.copy_verified(file.path, target, digest):
                raise OSError(f"Verification failed: {target}")
            cleanup.fsync_folder(target.parent)

    # Recheck the whole selection after confirmation, staging and flushing. Even a
    # newly ambiguous path in the last selection must stop the first move.
    current = plan_restore(compare_folders(vault, mirror), paths, vault, mirror, None)
    if current != plan:
        raise ValueError("The reviewed notes or mirror groups changed. Compare again.")
    _check_folders(backup)
    with cleanup.open_regular_file(manifest) as saved:
        if saved.read(len(contents) + 1) != contents:
            raise OSError(f"Recovery record changed: {manifest}")
    for item, record in zip(plan, records, strict=True):
        _install(item, record)


def _require_separate(first: Path, second: Path) -> None:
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


def _check_folders(folder: Path, *, missing_ok: bool = False, create: bool = False) -> None:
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
                cleanup.fsync_folder(path.parent)
                continue
            raise
        if not S_ISDIR(info.st_mode) or path.is_junction():
            raise OSError(f"Expected a folder without links: {path}")


def _check_backup(vault: Path, mirror: Path, backup: Path) -> None:
    """Check backup ancestors, separation from both trees and the vault device.

    Args:
        vault: Root containing the live notes.
        mirror: Root containing the read-only mirror groups.
        backup: The proposed recovery folder.

    Raises:
        OSError: If any folder is inaccessible or linked.
        ValueError: If two trees overlap.
        CleanupRefusedError: If the folder cannot be used for recovery.
    """
    _check_folders(vault)
    _check_folders(mirror)
    _require_separate(vault, mirror)
    _check_folders(backup, missing_ok=True)
    _require_separate(backup, mirror)
    _require_separate(backup, vault)
    cleanup.check_backup_dir(vault, backup)


def _note_folders(root: Path, findings: list[Finding]) -> Iterator[tuple[Path, set[str]]]:
    """Walk live folders without following links or opening special files.

    Args:
        root: The vault or mirror.
        findings: Where to report incomplete listings and unsafe entries.

    Yields:
        tuple[Path, set[str]]: Each folder and its Markdown names, including unsafe
            names so a missing version cannot silently change the kept copy.
    """
    pending = [root]
    while pending:
        folder = pending.pop()
        names = set()
        try:
            _check_folders(folder)
            for path in sorted(folder.iterdir()):
                if path.name.casefold() == ".trash":
                    continue
                info = path.lstat()
                if S_ISDIR(info.st_mode) and not path.is_junction():
                    pending.append(path)
                    continue
                if path.suffix.casefold() == ".md":
                    names.add(path.name)
                if not S_ISREG(info.st_mode):
                    findings.append(Finding(str(path), "incomplete", "link or special file"))
        except OSError as error:
            findings.append(Finding(str(folder), "incomplete", str(error)))
        else:
            yield folder, names


def _compare_note(vault: Path, path: str, group: Group) -> Finding:
    """Prefer exact hashes to clocks and let the existing rules guard restores.

    Args:
        vault: Root of the live notes.
        path: The note's exact relative path.
        group: Its sole matching mirror group.

    Returns:
        Finding: Evidence for this note and any eligible restore.

    Raises:
        OSError: If a parent folder or the note cannot be inspected.
    """
    if group.nested or group.slot_collisions:
        return Finding(path, "ambiguous", "rule 9: nested groups or shared copy number")
    target = vault / path
    _check_folders(target.parent)
    _check_folders(group.folder)
    info = target.lstat()
    note = CopyFile(target, 0, info.st_size, info.st_mtime_ns)
    contents = {
        n: read_content(
            file.path,
            scanned_size=file.size,
            scanned_mtime_ns=file.mtime_ns,
            opener=cleanup.open_regular_file,
        )
        for n, file in group.copies.items()
    }
    live = read_content(
        target,
        scanned_size=note.size,
        scanned_mtime_ns=note.mtime_ns,
        opener=cleanup.open_regular_file,
    )
    hashes = {n: c.sha256 for n, c in contents.items() if c.sha256 is not None}
    if (
        live.sha256 is None
        or len(hashes) != len(group.copies)
        or any(c.mtime_ns is None for c in group.copies.values())
    ):
        return Finding(path, "unreadable", "note or copy could not be read or changed during scan")

    kept = group.max_number
    detail = f"kept {group.kept.path.name}"
    if live.sha256 == hashes[kept]:
        return Finding(path, "in sync", detail)
    if live.sha256 in hashes.values():
        matched = next(n for n, digest in hashes.items() if digest == live.sha256)
        detail = f"matches {group.copies[matched].path.name}, {detail}"
        report = evaluate_group(group, contents)
        red = [f"rule {r.rule}" for r in report.results if r.status == Status.RED]
        if red:
            return Finding(
                path, "possible revert", f"{detail}, restore blocked by {', '.join(red)}"
            )
        return Finding(path, "possible revert", detail, Restore(note, live.sha256, group, hashes))
    if all(
        c.mtime_ns is not None and info.st_mtime_ns > c.mtime_ns for c in group.copies.values()
    ):
        return Finding(path, "newer in vault", "mtime only")
    return Finding(path, "diverged")


def _install(item: Restore, record: dict[str, str]) -> None:
    """Retain the original and install the staged file without replacing an arrival.

    Args:
        item: One reviewed possible revert.
        record: Its recovery paths and hashes in the manifest.

    Raises:
        OSError: If a file changed, a destination is occupied or a step failed.
    """
    note = item.note
    original = Path(record["original"])
    snapshot = Path(record["backup"])
    staged = Path(record["staged"])
    source = item.group.kept
    _check_group(item)
    for folder in (original.parent, note.path.parent, staged.parent, snapshot.parent):
        _check_folders(folder)
    if not cleanup.matches(source, record["source_sha256"], path=staged):
        raise OSError(f"Staged file changed: {staged}")
    if not cleanup.matches(note, item.sha256, path=snapshot) or not cleanup.matches(
        note, item.sha256
    ):
        raise OSError(f"Note or snapshot changed: {note.path}")
    cleanup.rename_without_replacing(note.path, original)
    cleanup.fsync_folder(original.parent)
    cleanup.fsync_folder(note.path.parent)

    _check_group(item)
    _check_folders(note.path.parent)
    _check_folders(original.parent)
    _check_folders(staged.parent)
    if not cleanup.matches(note, item.sha256, path=original):
        raise OSError(f"Original changed during move: {original}")
    if not cleanup.matches(source, record["source_sha256"], path=staged):
        raise OSError(f"Staged file changed: {staged}")
    cleanup.rename_without_replacing(staged, note.path)
    cleanup.fsync_folder(note.path.parent)
    cleanup.fsync_folder(staged.parent)
    if not cleanup.matches(source, record["source_sha256"], path=note.path):
        raise OSError(f"Installed file differs: {note.path}")
    if not cleanup.matches(note, item.sha256, path=original):
        raise OSError(f"Original edited during installation: {original}")


def _check_group(item: Restore) -> None:
    """Verify group membership and all hashes immediately before each move.

    Args:
        item: The reviewed group and its hashes.

    Raises:
        OSError: If the group no longer matches the review.
    """
    group = item.group
    _check_folders(group.folder)
    names = {
        p.name
        for p in group.folder.iterdir()
        if p.suffix.casefold() == ".md" and (not S_ISDIR(p.lstat().st_mode) or p.is_junction())
    }
    current, _ = groups_in_folder(group.folder, names, follow_symlinks=False)
    if group not in current or any(
        not cleanup.matches(file, item.hashes[n]) for n, file in group.copies.items()
    ):
        raise OSError(f"Mirror group changed: {group.plain_path}")
