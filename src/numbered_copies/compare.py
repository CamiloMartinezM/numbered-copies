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

from numbered_copies import cleanup, fileops
from numbered_copies.copies import (
    CopyFile,
    Group,
    group_key,
    group_unchanged,
    groups_in_folder,
    parse_copy_name,
    read_content,
)
from numbered_copies.rules import RuleResult, Status, evaluate_group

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
    warnings: tuple[RuleResult, ...] = ()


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
    _check_roots(vault, mirror)

    vault_errors: list[Finding] = []
    mirror_errors: list[Finding] = []
    notes: dict[str, list[str]] = defaultdict(list)
    groups: dict[str, list[Group]] = defaultdict(list)
    alternatives: dict[str, list[str]] = defaultdict(list)
    for folder, names in _note_folders(vault, vault_errors):
        for name in names:
            relative = (folder / name).relative_to(vault).as_posix()
            notes[group_key(relative)].append(relative)
    for folder, names in _note_folders(mirror, mirror_errors):
        found, _ = groups_in_folder(folder, names)
        local_keys = set()
        for group in found:
            key = group_key(group.relative_to(mirror))
            groups[key].append(group)
            local_keys.add(key)
        # a (2).md can match both a (2).md and a.md. Skip only the matches
        # already represented by a group in this folder.
        relative_folder = folder.relative_to(mirror)
        for name in names:
            relative = (relative_folder / name).as_posix()
            keys = {group_key(relative)}
            if parsed := parse_copy_name(name):
                keys.add(group_key((relative_folder / parsed[0]).as_posix()))
            for key in keys - local_keys:
                alternatives[key].append(relative)

    findings = vault_errors + mirror_errors
    for key in sorted(notes.keys() | groups.keys()):
        paths, matches = sorted(notes[key]), groups[key]
        if len(paths) > 1 or len(matches) > 1 or (matches and key in alternatives):
            labels = [f"vault/{p}" for p in paths]
            labels.extend(f"mirror/{g.relative_to(mirror)}" for g in matches)
            labels.extend(f"mirror/{p}" for p in alternatives[key])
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
                result = _compare_note(vault, mirror, paths[0], matches[0])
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
        ValueError: If the scan was incomplete, a selection is invalid, roots overlap
            or a vault or mirror path includes trash.
        OSError: If a root or ancestor is linked or inaccessible.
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
    _check_roots(vault, mirror, backup)
    return plan


def apply_restore(plan: list[Restore], vault: Path, mirror: Path, backup: Path) -> None:
    """Preserve both versions outside the vault before touching any live note.

    Args:
        plan: Selected candidates from `plan_restore`, in review order.
        vault: Absolute path to the live notes.
        mirror: Absolute path of the read-only mirror.
        backup: Empty or missing folder on the vault filesystem, outside both trees.

    Raises:
        ValueError: If the trees overlap, a vault or mirror path includes trash
            or the comparison has changed.
        CleanupRefusedError: If the backup cannot be used.
        OSError: If a file changed or a copy, flush, verification or move failed.
    """
    _check_roots(vault, mirror, backup)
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
    fileops.check_folders(backup, create=True)
    manifest = backup / "manifest.json"
    recovery = {"vault": str(vault), "mirror": str(mirror), "plan": records}
    contents = json.dumps(recovery, indent=2).encode()
    fileops.write_new_file(manifest, contents)

    for item, record in zip(plan, records, strict=True):
        fileops.check_folders(Path(record["original"]).parent, create=True)
        for file, target, digest in (
            (item.note, Path(record["backup"]), item.sha256),
            (item.group.kept, Path(record["staged"]), record["source_sha256"]),
        ):
            fileops.check_folders(file.path.parent)
            fileops.check_folders(target.parent, create=True)
            if file.size is None or not cleanup.copy_verified(
                file.path, target, digest, expected_size=file.size
            ):
                raise OSError(f"Verification failed: {target}")
            fileops.fsync_folder(target.parent)

    # Recheck the whole selection after confirmation, staging and flushing. Even a
    # newly ambiguous path in the last selection must stop the first move.
    current = plan_restore(compare_folders(vault, mirror), paths, vault, mirror, None)
    if current != plan:
        raise ValueError("The reviewed notes or mirror groups changed. Compare again.")
    for item, record in zip(plan, records, strict=True):
        fileops.check_folders(item.note.path.parent)
        fileops.require_single_link(item.note.path)
        _check_prepared_files(item, record)
    fileops.check_folders(backup)
    with fileops.open_regular_file(manifest) as saved:
        if saved.read(len(contents) + 1) != contents:
            raise OSError(f"Recovery record changed: {manifest}")
    for item, record in zip(plan, records, strict=True):
        _install(item, record)


def _check_roots(vault: Path, mirror: Path, backup: Path | None = None) -> None:
    """Require separate live trees and check the proposed backup when supplied.

    Args:
        vault: Root of the live notes.
        mirror: Root of the read-only mirror groups.
        backup: Optional recovery folder on the vault filesystem.

    Raises:
        OSError: If a root or ancestor is linked or inaccessible.
        ValueError: If two trees overlap or a vault or mirror path includes trash.
        CleanupRefusedError: If the folder cannot be used for recovery.
    """
    for root in (vault, mirror):
        fileops.check_folders(root)
        # A Windows short name can hide .trash. Resolve before each .. as well,
        # since resolving the whole path drops the folder it steps out of.
        parts = [*root.parts, *root.resolve(strict=True).parts]
        for path in (root, *root.parents):
            if path.name == "..":
                parts.extend(path.parent.resolve(strict=True).parts)
        if any(part.casefold() == ".trash" for part in parts):
            raise ValueError(f"Choose a live folder outside .trash: {root}")
    fileops.require_separate(vault, mirror)
    if backup is not None:
        fileops.check_folders(backup, missing_ok=True)
        fileops.require_separate(backup, mirror)
        fileops.require_separate(backup, vault)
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
            fileops.check_folders(folder)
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


def _compare_note(vault: Path, mirror: Path, path: str, group: Group) -> Finding:
    """Prefer exact hashes to clocks and let the existing rules guard restores.

    Args:
        vault: Root of the live notes.
        mirror: Root of the mirror, excluded from the numbered folder check.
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
    fileops.check_folders(target.parent)
    fileops.check_folders(group.folder)
    info = target.lstat()
    note = CopyFile(target, 0, info.st_size, info.st_mtime_ns)
    contents = {
        n: read_content(
            file.path,
            scanned_size=file.size,
            scanned_mtime_ns=file.mtime_ns,
        )
        for n, file in group.copies.items()
    }
    live = read_content(
        target,
        scanned_size=note.size,
        scanned_mtime_ns=note.mtime_ns,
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
        report = evaluate_group(group, contents, root=mirror)
        red = [f"rule {r.rule}" for r in report.results if r.status == Status.RED]
        if red:
            return Finding(
                path, "possible revert", f"{detail}, restore blocked by {', '.join(red)}"
            )
        warnings = tuple(r for r in report.results if r.status is Status.YELLOW)
        candidate = Restore(note, live.sha256, group, hashes, warnings)
        return Finding(path, "possible revert", detail, candidate)
    if all(
        c.mtime_ns is not None and info.st_mtime_ns > c.mtime_ns for c in group.copies.values()
    ):
        return Finding(path, "newer in vault", "mtime only")
    return Finding(path, "diverged")


def _check_prepared_files(item: Restore, record: dict[str, str]) -> None:
    """Verify both saved versions before the first move and again before this note moves.

    Args:
        item: The reviewed vault note and mirror group.
        record: Its recovery paths and hashes in the manifest.

    Raises:
        OSError: If either file changed or cannot be checked.
    """
    staged = Path(record["staged"])
    snapshot = Path(record["backup"])
    fileops.check_folders(staged.parent)
    if not cleanup.matches(item.group.kept, record["source_sha256"], path=staged, bounded=True):
        raise OSError(f"Staged file changed: {staged}")
    fileops.require_single_link(staged)
    fileops.check_folders(snapshot.parent)
    if not cleanup.matches(item.note, item.sha256, path=snapshot, bounded=True):
        raise OSError(f"Snapshot changed: {snapshot}")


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
    staged = Path(record["staged"])
    source = item.group.kept
    _check_group(item)
    _check_prepared_files(item, record)
    fileops.check_folders(original.parent)
    fileops.check_folders(note.path.parent)
    if not cleanup.matches(note, item.sha256):
        raise OSError(f"Note changed: {note.path}")
    fileops.require_single_link(note.path)
    cleanup.rename_without_replacing(note.path, original)
    fileops.fsync_folder(original.parent)
    fileops.fsync_folder(note.path.parent)

    _check_group(item)
    fileops.check_folders(note.path.parent)
    fileops.check_folders(original.parent)
    fileops.check_folders(staged.parent)
    if not cleanup.matches(note, item.sha256, path=original):
        raise OSError(f"Original changed during move: {original}")
    fileops.require_single_link(original)
    if not cleanup.matches(source, record["source_sha256"], path=staged, bounded=True):
        raise OSError(f"Staged file changed: {staged}")
    fileops.require_single_link(staged)
    cleanup.rename_without_replacing(staged, note.path)
    fileops.fsync_folder(note.path.parent)
    fileops.fsync_folder(staged.parent)
    if not cleanup.matches(source, record["source_sha256"], path=note.path):
        raise OSError(f"Installed file differs: {note.path}")
    fileops.require_single_link(note.path)
    if not cleanup.matches(note, item.sha256, path=original):
        raise OSError(f"Original edited during installation: {original}")
    fileops.require_single_link(original)


def _check_group(item: Restore) -> None:
    """Verify group membership and all hashes immediately before each move.

    Args:
        item: The reviewed group and its hashes.

    Raises:
        OSError: If the group no longer matches the review.
    """
    group = item.group
    if not group_unchanged(group, include_related_junctions=True) or any(
        not cleanup.matches(file, item.hashes[n]) for n, file in group.copies.items()
    ):
        raise OSError(f"Mirror group changed: {group.plain_path}")
