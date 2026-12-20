"""Review local evidence for missing and returning notes and act on one exact file."""

from __future__ import annotations

import hashlib
import json
import os
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from stat import S_ISDIR, S_ISREG

from numbered_copies import cleanup, fileops, trash_exports
from numbered_copies.copies import parse_copy_name, spelling_key
from numbered_copies.trash_exports import (
    FILE_PULLS,
    LOCAL_MISSING,
    REMOTE_MISSING,
    DriveFile,
    Plan,
    check_name,
)

__all__ = ["Inputs", "Review", "apply_review", "review", "select"]

_TRASH = "vault/.trash"
_REASONS = {
    LOCAL_MISSING: "local missing, planned remote removal",
    REMOTE_MISSING: "remote missing, planned local removal",
    **dict.fromkeys(FILE_PULLS, "planned pull"),
}


@dataclass(frozen=True)
class Inputs:
    """Absolute local paths to revisit after preparation."""

    vault: Path
    mirror: Path
    sync_plans: Path | None
    drive_trash: Path | None
    download: Path | None


@dataclass
class _Evidence:
    """Observations for one relative plain name, retaining every spelling and copy."""

    notes: dict[tuple[str, str], fileops.FileState] = field(default_factory=dict)
    plans: list[Plan] = field(default_factory=list)
    drive: list[DriveFile] = field(default_factory=list)


@dataclass
class Review:
    """The displayed evidence and the exact selections it can support."""

    inputs: Inputs
    folders: dict[str, tuple[int, int]] = field(default_factory=dict)
    extra: dict[Path, fileops.FileState] = field(default_factory=dict)
    groups: dict[str, _Evidence] = field(default_factory=lambda: defaultdict(_Evidence))
    lines: list[str] = field(default_factory=list)
    quarantine: dict[str, fileops.FileState] = field(default_factory=dict)
    restore: dict[str, fileops.FileState] = field(default_factory=dict)


@dataclass(frozen=True)
class _Action:
    """One selected source, its reviewed bytes and any missing destination folders."""

    name: str
    root: Path
    source: Path
    file: fileops.FileState
    restore: bool
    create: list[Path]


def review(inputs: Inputs) -> Review:
    """Scan both live trees, local trash and any supplied exports before reporting.

    Args:
        inputs: Local paths, including any proposed download.

    Returns:
        Review: Complete observations, report lines and eligible paths.

    Raises:
        OSError: If a scan, file or export is unsafe or incomplete.
        ValueError: If roots overlap or an export cannot be interpreted safely.
    """
    result = Review(inputs)
    for root in (inputs.vault, inputs.mirror):
        _check_path(root)
        fileops.check_folders(root)
    fileops.require_separate(inputs.vault, inputs.mirror)
    for path in (inputs.sync_plans, inputs.drive_trash, inputs.download):
        if path is None:
            continue
        _check_path(path, evidence=True)
        state = fileops.read_file(path)
        if path in result.extra or any(
            state.identity == other.identity for other in result.extra.values()
        ):
            raise ValueError(f"Supply separate evidence files: {path}")
        result.extra[path] = state
        if path == inputs.download:
            for root in (inputs.vault, inputs.mirror):
                fileops.require_separate(root, path)
            result.lines.append(f"download {path}  sha256 {state.sha256}")
            continue
        with fileops.open_regular_file(path) as handle:
            data = handle.read()
        if hashlib.sha256(data).hexdigest() != state.sha256:
            raise OSError(f"Export changed: {path}")
        text = data.decode("utf-8-sig")
        if path == inputs.sync_plans:
            plans = trash_exports.sync_plans(text)
            for plan in plans.active:
                result.groups[spelling_key(_plain(plan.path))].plans.append(plan)
            for plan in plans.dry:
                result.lines.append(_plan_line(plan, f"{_REASONS[plan.decision]} (ignored)"))
        else:
            for row in trash_exports.drive_files(text):
                if row.path is None:
                    result.lines.append(f"unmapped (information only)  {_drive_line(row)}")
                else:
                    result.groups[spelling_key(_plain(row.path))].drive.append(row)

    _scan(inputs.vault, "vault", result)
    _scan(inputs.mirror, "mirror", result)
    for key in sorted(result.groups):
        _report(result, result.groups[key])
    return result


def select(
    result: Review,
    quarantine: str | None,
    restore: str | None,
    sha256: str | None,
    backup: Path | None,
) -> _Action:
    """Bind the explicit selection to an observed file and its full SHA-256.

    Args:
        result: Complete review displayed by the command.
        quarantine: Exact live label including vault/ or mirror/.
        restore: Exact relative vault path.
        sha256: Reviewed source digest.
        backup: Optional for preview, required for apply.

    Returns:
        _Action: A single exclusive move or installation.

    Raises:
        ValueError: If the evidence, path or digest cannot support the selection.
        OSError: If a destination is occupied or unsafe.
        CleanupRefusedError: If the backup location is unsuitable.
    """
    inputs = result.inputs
    create: list[Path] = []
    if (restore is None) == (quarantine is None):
        raise ValueError("Select exactly one --quarantine or --restore path.")
    if restore is not None:
        if restore not in result.restore:
            raise ValueError("Expected an unambiguous --restore path with a verified source.")
        name, root = restore, inputs.vault
        source = inputs.download or root / ".trash" / name
        state = result.restore[name]
        target = root / name
        create = _missing_folders(root, target.parent)
        if not create:
            _require_free(target)
    else:
        assert quarantine is not None
        if quarantine not in result.quarantine:
            raise ValueError(
                "Quarantine needs an exact live path and a non-dry plan "
                "where the local note was missing."
            )
        side, name = quarantine.split("/", 1)
        root = inputs.vault if side == "vault" else inputs.mirror
        source = root / name
        state = result.quarantine[quarantine]
        if reason := cleanup.move_blocker(source.parent, [source]):
            raise OSError(reason)
    if sha256 is None or sha256.lower() != state.sha256:
        raise ValueError("Supply the full --sha256 of the displayed source. Review again.")
    if backup is not None:
        _check_backup(inputs, root, backup)
    return _Action(name, root, source, state, restore is not None, create)


def apply_review(result: Review, action: _Action, backup: Path) -> None:
    """Save recovery records, repeat the review and perform one no-replace move.

    Args:
        result: Evidence shown before confirmation.
        action: Selection bound to that evidence.
        backup: External folder on the filesystem of the tree to change.

    Raises:
        ValueError: If a path or the evidence became unsafe.
        CleanupRefusedError: If the recovery folder is unsuitable.
        OSError: If preparation, verification or the move fails.
    """
    inputs = result.inputs
    _check_backup(inputs, action.root, backup)
    fileops.check_folders(action.source.parent)
    if fileops.read_file(action.source) != action.file:
        raise OSError(f"Reviewed source changed: {action.source}")
    snapshot = backup / "files" / action.name
    old = backup / "staged" / action.name if action.restore else action.source
    new = inputs.vault / action.name if action.restore else backup / "originals" / action.name
    manifest = backup / "manifest.json"
    digest = action.file.sha256
    record = {
        "action": "restore" if action.restore else "quarantine",
        "source": str(action.source),
        "sha256": digest,
        "backup": str(snapshot),
        "create": list(map(str, action.create)),
        "from": str(old),
        "to": str(new),
        "evidence": {str(p): state.sha256 for p, state in result.extra.items()},
    }
    contents = json.dumps(record, indent=2).encode()
    fileops.check_folders(backup, create=True)
    fileops.write_new_file(manifest, contents)
    copies = [snapshot, old] if action.restore else [snapshot]
    for saved in copies:
        fileops.check_folders(saved.parent, create=True)
        fileops.check_folders(action.source.parent)
        if not cleanup.copy_verified(action.source, saved, digest):
            raise OSError(f"Snapshot verification failed: {saved}")
        fileops.fsync_folder(saved.parent)
    if not action.restore:
        fileops.check_folders(new.parent, create=True)

    if review(inputs) != result:
        raise OSError("Notes or evidence changed. Review again.")
    fileops.check_folders(backup)
    if fileops.read_file(manifest).sha256 != hashlib.sha256(contents).hexdigest():
        raise OSError(f"Recovery record changed: {manifest}")
    fileops.check_folders(snapshot.parent)
    if fileops.read_file(snapshot).sha256 != digest:
        raise OSError(f"Snapshot changed: {snapshot}")
    if action.restore and _missing_folders(inputs.vault, new.parent) != action.create:
        raise OSError(f"Destination folders changed: {new.parent}")
    if action.create:
        fileops.check_folders(old.parent)
        if fileops.read_file(old).sha256 != digest:
            raise OSError(f"Staged file changed: {old}")
    for folder in action.create:
        fileops.check_folders(folder.parent)
        _require_free(folder)
        folder.mkdir()
        fileops.fsync_folder(folder.parent)
    fileops.check_folders(new.parent)
    fileops.check_folders(old.parent)
    expected = fileops.read_file(old)
    if expected.sha256 != digest or (not action.restore and expected != action.file):
        raise OSError(f"Source changed: {old}")
    _require_free(new)
    cleanup.rename_without_replacing(old, new)
    for parent in (old.parent, new.parent):
        fileops.check_folders(parent)
        fileops.fsync_folder(parent)
    _require_free(old)
    if fileops.read_file(new) != expected or new.name not in os.listdir(new.parent):
        raise OSError(f"Moved file changed: {new}")


def _scan(root: Path, side: str, result: Review) -> None:
    """Walk complete local trees without treating trash or unsafe files as live notes.

    Args:
        root: One of the two checked roots.
        side: Its label in the report.
        result: Where to collect exact names and file and folder identities.

    Raises:
        OSError: On an incomplete listing, link, ambiguous name or unstable read.
        ValueError: On an unsafe spelling.
    """
    pending = [root]
    seen = set()
    device = root.lstat().st_dev
    evidence = {state.identity for state in result.extra.values()}
    while pending:
        folder = pending.pop()
        fileops.check_folders(folder)
        info = folder.lstat()
        identity = info.st_dev, info.st_ino
        if identity in seen or info.st_dev != device:
            raise OSError(f"Repeated folder or different filesystem: {folder}")
        seen.add(identity)
        result.folders[str(folder)] = identity
        names = set()
        for path in sorted(folder.iterdir()):
            check_name(path.name)
            key = spelling_key(path.name)
            if key in names:
                raise OSError(f"Ambiguous spelling: {path}")
            names.add(key)
            if key in trash_exports.SKIP_FOLDERS or (
                key == ".trash" and (side != "vault" or folder != root)
            ):
                continue
            info = path.lstat()
            if key == ".trash" and (path.name != ".trash" or not S_ISDIR(info.st_mode)):
                raise OSError(f"Expected a local .trash folder: {path}")
            if info.st_dev != device or path.is_junction():
                raise OSError(f"Junction or different filesystem: {path}")
            if S_ISDIR(info.st_mode):
                pending.append(path)
            elif not S_ISREG(info.st_mode):
                raise OSError(f"Link or special file: {path}")
            elif path.suffix.casefold() == ".md" and (info.st_dev, info.st_ino) not in evidence:
                name = path.relative_to(root).as_posix()
                label = side
                if name.startswith(".trash/"):
                    label, name = _TRASH, name.removeprefix(".trash/")
                group = result.groups[spelling_key(_plain(name))]
                group.notes[label, name] = fileops.read_file(path)


def _report(result: Review, group: _Evidence) -> None:
    """Explain one group and restrict actions to the paths its evidence supports.

    Args:
        result: Report and permitted selections to populate.
        group: All observed spellings and evidence for this relative plain path.

    Raises:
        OSError: If a purportedly missing vault path is occupied or unsafe.
    """
    live = {(s, p): f for (s, p), f in group.notes.items() if s != _TRASH}
    trash = {p: f for (s, p), f in group.notes.items() if s == _TRASH}
    plans = group.plans
    missing = {p.path for p in plans if p.decision == LOCAL_MISSING}
    remote = {p.path for p in plans if p.decision == REMOTE_MISSING}
    paths = {p for _, p in group.notes} | {p.path for p in plans}
    mapped = {row.path for row in group.drive if row.path}
    paths.update(mapped)
    plain = {_plain(path) for path in paths}
    if not (trash or plans or group.drive) and paths == plain and len(paths) == 1:
        name = next(iter(paths))
        if (
            len(live) == 2
            and group.notes["vault", name].sha256 == group.notes["mirror", name].sha256
        ):
            return

    reason = ""
    if len(plain) != 1:
        reason = "ambiguous path spellings"
    elif any(_plain(p) != p and spelling_key(p) in result.groups for p in paths | plain):
        reason = "nested numbered names"
    elif missing and remote:
        reason = "opposite planned deletion directions"
    elif len({(p.time, p.path) for p in plans}) != len(
        {(p.time, p.path, p.decision) for p in plans}
    ):
        reason = "different decisions at the same time"
    elif len(mapped) != len(group.drive):
        reason = "multiple Drive IDs for one path"
    elif any(
        row.path in trash and row.sha256 and trash[row.path].sha256 != row.sha256
        for row in group.drive
        if row.path
    ):
        reason = "local and Drive trash checksums differ"

    returns = {f"{s}/{p}": f for (s, p), f in live.items() if p in missing or _plain(p) in missing}
    absent = {p for p in remote | mapped if ("vault", p) not in live}
    finding_paths = sorted(plain)
    if reason:
        title = f"conflicting evidence  {reason}"
    elif returns:
        title = "possible return  live file matches a plan that saw the local note missing"
        result.quarantine.update(returns)
    elif absent and not missing:
        finding_paths = sorted(absent)
        for path in finding_paths:
            target = result.inputs.vault / path
            if not _missing_folders(result.inputs.vault, target.parent):
                _require_free(target)
        title = "possible loss  no exact live vault note"
    elif remote:
        title = "uncertain  planned local removal but a vault note is present"
    elif trash:
        title = "uncertain  local trash cannot establish deletion intent"
    elif not live:
        title = "uncertain  plan without a live match"
    elif not plans and len(live) == 1:
        title = f"uncertain  only observed in {next(iter(live))[0]}"
    else:
        title = "uncertain  no corroborated deletion direction"
    result.lines.append(f"{title}  {', '.join(finding_paths)}")
    for (side, path), state in sorted(group.notes.items()):
        result.lines.append(f"  {side}/{path}  sha256 {state.sha256}")
    result.lines.extend(_active_plan_lines(plans))
    for row in group.drive:
        result.lines.append(f"  {row.path}  {_drive_line(row)}")

    if reason or missing:
        return
    download = result.inputs.download
    sources = trash
    if download:
        sources = {
            r.path: result.extra[download]
            for r in group.drive
            if r.path and r.sha256 == result.extra[download].sha256
        }
    result.restore.update({p: f for p, f in sources.items() if ("vault", p) not in live})


def _active_plan_lines(plans: list[Plan]) -> list[str]:
    """Distinguish a later planned pull at the exact same path from an earlier one.

    Args:
        plans: Active proposals in chronological order.

    Returns:
        list[str]: One line per proposal for this group.
    """
    lines = []
    deletions: dict[str, int] = {}
    for plan in plans:
        detail = _REASONS[plan.decision]
        if plan.decision not in FILE_PULLS:
            deletions[plan.path] = plan.time
        elif plan.path in deletions and plan.time > deletions[plan.path]:
            detail = "later planned pull"
        lines.append(_plan_line(plan, detail))
    return lines


def _plan_line(plan: Plan, detail: str) -> str:
    """Keep each proposal on one line even when a dry label contains line breaks."""
    path = plan.path if plan.path.isprintable() else repr(plan.path)
    return f"  {plan.time} {plan.trigger}  {path}  {detail}"


def _drive_line(row: DriveFile) -> str:
    """Include the ID even for identical names and preserve an unknown time."""
    digest = f"  sha256 {row.sha256}" if row.sha256 else ""
    return f"Drive trash ID {row.id}  name {row.name!r}  trashedTime {row.time}{digest}"


def _plain(path: str) -> str:
    """Associate copies only with the plain name in their exact relative folder."""
    note = PurePosixPath(path)
    parsed = parse_copy_name(note.name)
    # Do not let a plan for Holiday.md authorize moving Holiday (2001).md.
    if parsed and parsed[1] < 1000:
        return note.with_name(parsed[0]).as_posix()
    return path


def _check_path(path: Path, *, evidence: bool = False, missing_ok: bool = False) -> None:
    """Reject traversal, device names, trash roots and aliases before reading inputs.

    Args:
        path: Explicit local path.
        evidence: Allow reading an explicit export from the plugin's debug folder.
        missing_ok: Allow a proposed backup directory that does not exist.

    Raises:
        OSError: If a parent is unsafe or the final name is an alias.
        ValueError: If the input contains an unsafe component.
    """
    if not path.name or not path.is_absolute() or path.drive.startswith("\\"):
        raise ValueError(f"Expected a local absolute path: {path}")
    for part in path.parts[1:]:
        check_name(part)
    fileops.check_folders(path.parent, missing_ok=missing_ok)
    # A Windows short name can conceal a protected folder in any ancestor.
    blocked = {".trash", ".obsidian"} if evidence else trash_exports.SKIP_FOLDERS | {".trash"}
    for part in (*path.parent.resolve().parts, path.name):
        if part.casefold() in blocked:
            raise ValueError(f"Choose a path outside {part}: {path}")
    try:
        path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return
        raise
    names = os.listdir(path.parent)
    if [n for n in names if spelling_key(n) == spelling_key(path.name)] != [path.name]:
        raise OSError(f"Expected one exact spelling: {path}")


def _missing_folders(root: Path, parent: Path) -> list[Path]:
    """Require exact existing folders and list any missing parents in creation order.

    Args:
        root: Checked vault root.
        parent: Parent of the selected restore name.

    Returns:
        list[Path]: Folders to create exclusively.

    Raises:
        OSError: If a folder is aliased, linked or occupied by a file.
    """
    folder = root
    create: list[Path] = []
    for name in parent.relative_to(root).parts:
        folder /= name
        if create:
            create.append(folder)
        elif name not in os.listdir(folder.parent):
            _require_free(folder)
            create.append(folder)
        else:
            fileops.check_folders(folder)
    return create


def _require_free(path: Path) -> None:
    """Check both the listing and direct lookup for occupied aliases.

    Args:
        path: A proposed name in an existing folder.

    Raises:
        OSError: If another entry occupies the name or the lookup fails.
    """
    target_key = spelling_key(path.name)
    if any(spelling_key(name) == target_key for name in os.listdir(path.parent)):
        raise FileExistsError(f"Expected a free path: {path}")
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError(f"Expected a free path: {path}")


def _check_backup(inputs: Inputs, root: Path, backup: Path) -> None:
    """Require an empty or missing external folder on the affected filesystem.

    Args:
        inputs: Both trees to keep separate from the backup.
        root: The tree the decision will change.
        backup: Proposed recovery folder.

    Raises:
        ValueError: If the folder overlaps a tree or has an unsafe name.
        OSError: If the folders cannot be checked.
        CleanupRefusedError: If the backup location is unsuitable.
    """
    _check_path(backup, missing_ok=True)
    fileops.check_folders(backup, missing_ok=True)
    for tree in (inputs.vault, inputs.mirror):
        fileops.check_folders(tree)
        fileops.require_separate(tree, backup)
    cleanup.check_backup_dir(root, backup)
