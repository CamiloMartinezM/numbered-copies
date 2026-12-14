"""Plan and apply a cleanup: keep each group's highest-numbered copy under the plain name.

Every file the cleanup removes is first copied into the ``files`` folder of a backup folder
outside the scanned folder, keeping its path relative to the scanned folder, and every action is
recorded in the backup folder's ``manifest.json``. The first manifest, written before any group is
touched, holds the plan: every copy of every planned group with its size, time and hash, which are
deleted, which is kept, and the plain name. A ``journal.jsonl`` beside the manifest gets each
group's verified backups before the group's first deletion, and each deletion and rename right
after it happens, so a run that ends abruptly still leaves a record of where the backup of every
deleted file is. The manifest, the journal and the manifest's temporary file stay at the top of
the backup folder, where no scanned file's name can reach them. A run reserves its backup folder
before it writes anything into it, so two runs never share one. Each file is checked against the
size, time, and SHA-256 that `check` recorded right before it is touched, so a sync client that
edits or renumbers files during the run makes the cleanup skip the group, or stop the run once a
file of it was deleted, instead of deleting the wrong file.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import json
import os
import shutil
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISDIR
from typing import TYPE_CHECKING, Literal

from numbered_copies import __version__
from numbered_copies.copies import group_key, parse_copy_name
from numbered_copies.rules import Status

if TYPE_CHECKING:
    from collections.abc import Callable

    from numbered_copies.copies import CopyFile
    from numbered_copies.rules import FolderReport, GroupReport

__all__ = [
    "CleanupRefusedError",
    "CleanupStoppedError",
    "GroupOutcome",
    "PlannedGroup",
    "apply_cleanup",
    "check_backup_dir",
    "default_backup_dir",
    "needs_include_warned",
    "plan_cleanup",
]

_HASH_CHUNK = 1024 * 1024

# The backups live in this folder of the backup folder, apart from the manifest and its
# temporary file, so no scanned file's name can collide with them.
_BACKUP_FILES = "files"

# The manifest at the top of the backup folder. A run also reserves the folder by creating it.
_MANIFEST = "manifest.json"

# The journal beside the manifest: one JSON object per line, appended and flushed as the run goes.
_JOURNAL = "journal.jsonl"

# Win32 values for the probe in `_windows_delete_error`.
_DELETE = 0x0001_0000
_FILE_SHARE_ALL = 0x7  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x0020_0000
_ERROR_SHARING_VIOLATION = 32

# Values for the no-replace rename in `_rename_without_replacing`, from the system headers.
_AT_FDCWD = -100  # Linux: paths are relative to the current folder
_RENAME_NOREPLACE = 1  # Linux: `renameat2` flag, fail with EEXIST instead of replacing
_RENAME_EXCL = 0x4  # macOS: `renamex_np` flag, fail with EEXIST instead of replacing


@dataclass(frozen=True)
class PlannedGroup:
    """What the cleanup will do to one group.

    Attributes:
        report: The group's check report; its contents hold the hashes to verify against.
        delete: Copies to back up and delete, from the highest number down to the plain file.
        keep: The kept copy, `(max)`.
        target: The plain file's path, which the kept copy takes.
    """

    report: GroupReport
    delete: list[CopyFile]
    keep: CopyFile
    target: Path


@dataclass(frozen=True)
class GroupOutcome:
    """What happened to one group.

    Attributes:
        group: The group's relative path.
        status: ``"done"``; ``"skipped"`` when anything goes wrong before the group's first
            deletion (a file changed after the check or after its backup, or cannot be deleted
            or renamed, or something other than the group's own plain file holds the plain
            name, or a backup fails or differs, or a file of the group's name that the check did
            not see appears), so no file of the group was deleted and the run continues; or
            ``"stopped"`` when something goes wrong after the first deletion (a file of the
            group's name besides the plain file, which holds the kept copy, is left once the
            kept copy is renamed), which also ends the run. A journal that cannot be written
            gives ``"skipped"`` or ``"stopped"`` the same way, and ends the run too, by
            `CleanupStoppedError`.
        detail: A short explanation.
        actions: The backups, deletions, and renames performed, as recorded in the manifest and
            the journal. A skipped group keeps the backups it had made.
    """

    group: str
    status: Literal["done", "skipped", "stopped"]
    detail: str
    actions: list[dict[str, object]] = field(default_factory=list)


class CleanupRefusedError(Exception):
    """The cleanup cannot start: a group is flagged, or the backup folder is unusable."""


class CleanupStoppedError(Exception):
    """The run ended early because its manifest or journal could not be written.

    Attributes:
        outcomes: One outcome per group handled, in plan order, the group that met the problem
            last. The files are in the state these outcomes describe.
    """

    def __init__(self, message: str, outcomes: list[GroupOutcome]) -> None:
        """Keep the outcomes next to the message.

        Args:
            message: What happened and where the backups and records are.
            outcomes: The groups handled so far.
        """
        super().__init__(message)
        self.outcomes = outcomes


class _RecordError(Exception):
    """A record of the run's progress cannot be written to the journal; the run ends."""


def plan_cleanup(
    report: FolderReport, *, skip_flagged: bool, include_warned: bool = False
) -> tuple[list[PlannedGroup], list[GroupReport]]:
    """Decide which groups to clean and in which order to delete their copies.

    Clear groups and accepted groups are always planned, except an accepted group inside a
    numbered folder; warned groups are planned only on request (`needs_include_warned`).

    Args:
        report: The folder report from `check_folder`.
        skip_flagged: Leave flagged (red) groups out instead of refusing the whole cleanup.
        include_warned: Also clean the groups that need it: warned (yellow) groups that were not
            accepted, and accepted groups inside numbered folders.

    Returns:
        tuple[list[PlannedGroup], list[GroupReport]]: The groups to clean and the flagged
            groups left out.

    Raises:
        CleanupRefusedError: If a group is flagged and `skip_flagged` is False.
    """
    flagged = [g for g in report.groups if g.verdict is Status.RED]
    if flagged and not skip_flagged:
        raise CleanupRefusedError(_flagged_refusal(flagged))
    planned = []
    for group_report in report.groups:
        if group_report.verdict is Status.RED:
            continue
        if needs_include_warned(group_report) and not include_warned:
            continue
        group = group_report.group
        delete = [
            copy for number, copy in reversed(group.copies.items()) if number != group.max_number
        ]
        planned.append(PlannedGroup(group_report, delete, group.kept, group.plain_path))
    return planned, flagged


def needs_include_warned(group_report: GroupReport) -> bool:
    """Say whether `clean` leaves a group out unless ``--include-warned`` is given.

    A warned group needs the option. Accepting a group after a review covers its red results,
    so an accepted group is cleaned without the option, unless it lies inside a numbered
    folder: that warning (rule 10) is about where the group is, which the review of its files
    does not cover. Flagged groups are left out whatever the option says, so they do not need
    it.

    Args:
        group_report: The group's check report.

    Returns:
        bool: True for a warned group that was not accepted, and for any warned group with a
            rule 10 result; False for clear and flagged groups and for other accepted groups.
    """
    if group_report.verdict is not Status.YELLOW:
        return False
    in_numbered_folder = any(
        result.rule == 10 and result.status is Status.YELLOW for result in group_report.results
    )
    return in_numbered_folder or not group_report.accepted


def default_backup_dir(root: Path, now: datetime) -> Path:
    """Return the default backup folder for a cleanup of `root` started at `now`.

    Args:
        root: The scanned folder.
        now: When the cleanup starts.

    Returns:
        Path: ``~/numbered-copies-backups/<folder name>-<YYYYmmdd-HHMMSS>``, with ``-2``,
            ``-3``, ... added to the name when a run started in the same second already took it.

    Raises:
        CleanupRefusedError: If a file-system error, such as a ``~/numbered-copies-backups``
            that cannot be searched, stops the look for a name that is not taken.
    """
    name = root.resolve().name or "root"
    taken = Path.home() / "numbered-copies-backups" / f"{name}-{now:%Y%m%d-%H%M%S}"
    backup_dir = taken
    suffix = 2
    try:
        while _exists(backup_dir):
            backup_dir = taken.with_name(f"{taken.name}-{suffix}")
            suffix += 1
    except OSError as error:
        raise _cannot_check(backup_dir, error) from error
    return backup_dir


def check_backup_dir(root: Path, backup_dir: Path) -> None:
    """Refuse a backup folder that cannot take a cleanup of `root`.

    The command runs this before it asks for confirmation, and `apply_cleanup` runs it again
    before it creates anything, so both refuse the same folders.

    Args:
        root: The scanned folder.
        backup_dir: The backup folder; it must be missing or an empty folder outside `root`,
            and when it is missing, the nearest folder above it that exists must be a folder.

    Raises:
        CleanupRefusedError: If `backup_dir` overlaps `root`, is an existing file, lies below
            an existing file, or holds files already, or if a file-system error stops the
            check from looking at it, as a folder without permissions does.
    """
    try:
        root_abs, backup_abs = root.resolve(), backup_dir.resolve()
        if backup_abs.is_relative_to(root_abs) or root_abs.is_relative_to(backup_abs):
            raise CleanupRefusedError(f"The backup folder must lie outside {root}: {backup_dir}")
        if _exists(backup_dir) and not backup_dir.is_dir():
            raise CleanupRefusedError(
                f"The backup folder must be a folder, not a file: {backup_dir}"
            )
        for parent in backup_dir.parents:
            if _exists(parent):
                if not parent.is_dir():
                    raise CleanupRefusedError(
                        f"The backup folder cannot be created below a file: {backup_dir} "
                        f"(the file is {parent})"
                    )
                break
        if _exists(backup_dir) and any(backup_dir.iterdir()):
            raise CleanupRefusedError(f"The backup folder must be empty: {backup_dir}")
    except OSError as error:
        raise _cannot_check(backup_dir, error) from error


def apply_cleanup(
    plan: list[PlannedGroup],
    *,
    root: Path,
    backup_dir: Path,
    on_group: Callable[[GroupOutcome], None] | None = None,
) -> list[GroupOutcome]:
    """Clean the planned groups one by one, backing up every copy before anything is deleted.

    For each group: verify every copy against the check, that the group's files can be
    deleted and renamed (a writable folder on POSIX; on Windows, files that are not read-only
    and not held open by another program), and that nothing but the group's own plain file
    holds the plain name the kept copy will take (a folder or a link does), back up every copy
    (the kept one too) and verify the backups, verify every copy again and that the folder holds
    no other file of the group's name than the ones the check saw, delete the others from the
    highest number down (verifying each right before deleting it), give the kept copy the plain
    name (without replacing anything that took the name since), and verify the result: the plain
    name holds the kept copy and is the only file of the group's name left. Any problem before
    the first deletion, a file-system error included, skips the group and the run continues; any
    problem after it stops the run.
    The manifest is written as soon as the backup folder exists, with the plan of every group in
    it, and rewritten after each group. Before a group's first deletion its backups are flushed
    to disk and recorded in the journal, ``journal.jsonl`` at the top of the backup folder, and
    every deletion and rename is recorded there right after it happens, before anything else is
    changed, so the records show where the backup of every deleted file is even when the run
    ends abruptly. A manifest or journal that cannot be written ends the run. An interruption
    such as Ctrl+C is recorded and then re-raised.

    The backup folder is reserved for this run before anything is written into it: a missing
    folder is created exclusively, and a folder that exists is claimed by creating its
    ``manifest.json`` exclusively. A run that loses either race to another run is refused. So
    is a run whose backup folder cannot be created or claimed, or whose first manifest cannot
    be written: nothing has been copied or deleted at that point.

    Args:
        plan: Groups from `plan_cleanup`.
        root: The scanned folder; backups keep paths relative to it.
        backup_dir: Empty or missing folder outside `root` for backups and the manifest. The
            backups go to its ``files`` folder, and the manifest to its top. No other run may
            use it.
        on_group: Called with each group's outcome, for progress output.

    Returns:
        list[GroupOutcome]: One outcome per group handled, in plan order.

    Raises:
        CleanupRefusedError: If `check_backup_dir` refuses `backup_dir`, if a file-system error
            stops the run from looking at it, another run reserves it first, or a file-system
            error stops the run from creating the folder or writing the first manifest.
        CleanupStoppedError: If, after a group was started, the journal cannot be written
            before one of its changes, or the manifest cannot be written after it. The group
            that met the problem is the last outcome, and no later group is touched.
        KeyboardInterrupt: If the run is interrupted, for example with Ctrl+C. The group in
            progress is first recorded in the manifest as ``"stopped"`` with the detail
            ``"interrupted"``. When the manifest cannot be written either, the interrupt is
            still raised, with a note about it. Any other exception that is not an ``OSError``
            is recorded and re-raised the same way.
    """
    try:
        existed = _exists(backup_dir)
    except OSError as error:
        raise _cannot_check(backup_dir, error) from error
    check_backup_dir(root, backup_dir)
    _reserve_backup_dir(backup_dir, existed=existed)

    recorded: list[dict[str, object]] = []
    manifest: dict[str, object] = {
        "tool": f"numbered-copies {__version__}",
        "root": str(root),
        "backup_dir": str(backup_dir),
        "started": datetime.now(tz=UTC).astimezone().isoformat(timespec="seconds"),
        "plan": [_plan_entry(planned, root) for planned in plan],
        "groups": recorded,
    }
    try:
        _write_manifest(backup_dir, manifest)
    except OSError as error:
        # Nothing was copied or deleted yet, so the whole run is refused.
        raise CleanupRefusedError(
            f"The manifest cannot be written to the backup folder {backup_dir}: {error}. Nothing "
            "was copied or deleted; remove what this run left in the backup folder before you "
            "try again."
        ) from error
    outcomes = []
    for planned in plan:
        name = planned.report.group.relative_to(root)
        actions: list[dict[str, object]] = []
        problem: str | None = None
        journal_failed = False
        try:
            outcome = _clean_group(planned, root=root, backup_dir=backup_dir, actions=actions)
        except _RecordError as error:
            # The group ends where it is, and so does the run: nothing may change without a record.
            problem = str(error)
            journal_failed = True
            status: Literal["skipped", "stopped"] = (
                "stopped" if _has_deleted(actions) else "skipped"
            )
            outcome = GroupOutcome(name, status, problem, actions)
        except OSError as error:
            # An unexpected file-system error is handled like any other problem in the group.
            status = "stopped" if _has_deleted(actions) else "skipped"
            outcome = GroupOutcome(name, status, f"{type(error).__name__}: {error}", actions)
        except BaseException as interrupt:
            # Ctrl+C or similar: record what this group already did, then let it propagate. A
            # manifest that cannot be written must not hide the interrupt, so the failure is
            # attached to it as a note instead.
            recorded.append(asdict(GroupOutcome(name, "stopped", "interrupted", actions)))
            try:
                _write_manifest(backup_dir, manifest)
            except OSError as error:
                interrupt.add_note(
                    f"manifest.json could not be rewritten after the interruption ({error}), so "
                    f"it lacks {name}. journal.jsonl holds what that group recorded: its backups "
                    "once it reached its first deletion, and its deletions up to the last one "
                    f"recorded. The backup folder is {backup_dir}."
                )
            raise
        outcomes.append(outcome)
        recorded.append(asdict(outcome))
        manifest_written = True
        try:
            _write_manifest(backup_dir, manifest)
        except OSError as error:
            manifest_written = False
            problem = problem or f"the manifest cannot be written: {error}"
        if on_group is not None:
            on_group(outcome)
        if problem is not None:
            raise CleanupStoppedError(
                f"At {name}, {problem}. No later group was touched. "
                + _where_things_stand(
                    backup_dir,
                    journal_failed=journal_failed,
                    manifest_written=manifest_written,
                    group_deleted=outcome.status != "skipped",
                    has_backups=any(
                        action["action"] == "backup" for o in outcomes for action in o.actions
                    ),
                ),
                outcomes,
            )
        if outcome.status == "stopped":
            break
    return outcomes


def _where_things_stand(
    backup_dir: Path,
    *,
    journal_failed: bool,
    manifest_written: bool,
    group_deleted: bool,
    has_backups: bool,
) -> str:
    """Say what the backup folder holds when a record could not be written, by cause.

    The journal is the record that failed in one case and the only complete one in the other, so
    the text says which file can be trusted for what: the journal holds the backups of a group
    only once the group reached its first deletion, and may not exist, or lack its last lines,
    when it is the record that could not be written.

    Args:
        backup_dir: The backup folder.
        journal_failed: True when the journal could not be written, False when the manifest
            could not.
        manifest_written: Whether the manifest could be written after the group.
        group_deleted: False when the group was skipped, so it never reached its first deletion
            and has no lines in the journal.
        has_backups: Whether this or an earlier group made a backup, so that the ``files``
            folder holds something.

    Returns:
        str: Sentences for the end of the message of `CleanupStoppedError`.
    """
    text = f"The backup folder is {backup_dir}"
    text += "; its files folder holds the backups. " if has_backups else ". "
    if journal_failed and manifest_written:
        text += (
            "manifest.json holds the plan and what was done, this group included; journal.jsonl "
            "may be missing or lack its last lines. "
        )
    elif journal_failed:
        text += (
            "manifest.json holds the plan and the groups before this one, but not this group; "
            "journal.jsonl may be missing or lack its last lines. "
        )
    else:
        text += (
            "manifest.json holds the plan and the groups before this one; journal.jsonl lists the "
            "backups, deletions and renames of every group that got as far as its first deletion"
        )
        text += (
            ", this one included. "
            if group_deleted
            else ". This group was skipped, so nothing of it was deleted. "
        )
    return (
        text + "Compare the plan in manifest.json with the scanned folder to see what was deleted."
    )


def _flagged_refusal(flagged: list[GroupReport]) -> str:
    """Explain why flagged groups stop the cleanup and what the user can do about them.

    `--accept` is suggested only when some flagged group can be accepted; groups that fail
    rule 9 cannot be, and are counted.

    Args:
        flagged: The flagged groups; not empty.

    Returns:
        str: The refusal message.
    """
    count = len(flagged)
    blocked = sum(not group.acceptable for group in flagged)
    message = f"{count} group{'s are' if count != 1 else ' is'} flagged red"
    if blocked == count:
        return (
            f"{message} and {'all fail' if count != 1 else 'fails'} rule 9, which cannot be "
            f"accepted. Review {'them' if count != 1 else 'it'}, or leave flagged groups out "
            "with --skip-flagged."
        )
    if blocked:
        message += f" ({blocked} fail{'s' if blocked == 1 else ''} rule 9 and cannot be accepted)"
    return (
        f"{message}. Review {'them' if count != 1 else 'it'}, then accept reviewed groups with "
        "--accept or leave flagged groups out with --skip-flagged."
    )


def _reserve_backup_dir(backup_dir: Path, *, existed: bool) -> None:
    """Reserve the backup folder for this run, so that no other run writes into it.

    The parent folders of a folder that was missing are created first, in whatever way they
    can be. The folder itself is then created with ``mkdir`` and no ``exist_ok``, so only one
    run creates it. Either way the run then creates ``manifest.json`` exclusively, which
    settles two runs that both found the folder empty. `_write_manifest` replaces that empty
    file at once, and may replace the manifest again whenever the run needs to. Only a
    ``FileExistsError`` from those last two steps means that another run was first.

    Args:
        backup_dir: The backup folder.
        existed: Whether the folder existed when `check_backup_dir` was called; the folder is
            created only when it did not.

    Raises:
        CleanupRefusedError: If the folder, or its ``manifest.json``, is already there because
            another run was first, or if any other file-system error, such as a vanished or
            read-only folder or a file where a parent folder should be, stops the reservation.
    """
    try:
        if not existed:
            backup_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            if not existed:
                backup_dir.mkdir()
            (backup_dir / _MANIFEST).touch(exist_ok=False)
        except FileExistsError as error:
            raise CleanupRefusedError(
                f"The backup folder is in use by another run: {backup_dir}"
            ) from error
    except OSError as error:
        raise CleanupRefusedError(
            f"The backup folder cannot be used: {backup_dir}: {error}"
        ) from error


def _plan_entry(planned: PlannedGroup, root: Path) -> dict[str, object]:
    """Describe what the cleanup will do to one group, for the manifest.

    Args:
        planned: The group's plan.
        root: The scanned folder, for the group's relative path.

    Returns:
        dict[str, object]: The group's relative path; every copy with its number, path, size,
            modification time in nanoseconds, and SHA-256 as the check recorded them; the paths
            to delete, from the highest number down; the path of the kept copy; and the path
            the kept copy will take, the plain name.
    """
    group = planned.report.group
    return {
        "group": group.relative_to(root),
        "copies": [
            {
                "number": number,
                "path": str(copy.path),
                "size": copy.size,
                "mtime_ns": copy.mtime_ns,
                "sha256": planned.report.contents[number].sha256,
            }
            for number, copy in group.copies.items()
        ],
        "delete": [str(copy.path) for copy in planned.delete],
        "keep": str(planned.keep.path),
        "target": str(planned.target),
    }


def _clean_group(
    planned: PlannedGroup, *, root: Path, backup_dir: Path, actions: list[dict[str, object]]
) -> GroupOutcome:
    """Back up, delete, rename, and verify one group.

    Args:
        planned: The group's plan.
        root: The scanned folder.
        backup_dir: The backup folder.
        actions: List the performed actions are appended to, so they survive an exception.

    Returns:
        GroupOutcome: ``"done"``; ``"skipped"`` when a problem is found before the first
            deletion, so no file of the group was deleted; or ``"stopped"`` when one is found
            after it.

    Raises:
        OSError: If copying, deleting, or renaming fails in a way not handled here; the
            caller records it as ``"skipped"`` before the first deletion and as ``"stopped"``
            after it.
        _RecordError: If the journal cannot be written; the caller ends the run, with the group
            ``"skipped"`` before the first deletion and ``"stopped"`` after it.
    """
    group = planned.report.group
    name = group.relative_to(root)
    hashes = {number: planned.report.contents[number].sha256 for number in group.copies}
    kept_sha = hashes[planned.keep.number]

    # 1. Every copy must still be exactly what the check saw, the group must be changeable, and
    # the plain name must be free for the kept copy.
    for number, copy in group.copies.items():
        if not _matches(copy, hashes[number]):
            label = "plain file" if number == 0 else f"({number})"
            return GroupOutcome(name, "skipped", f"{label} changed after the check; untouched")
    blocker = _deletion_blocker(planned) or _plain_name_holder(planned)
    if blocker is not None:
        return GroupOutcome(name, "skipped", f"{blocker}; untouched")

    # 2. Back up every copy, the kept one first, flush each backup to disk, and verify it after the
    # flush, so that nothing done to the file can change a backup unnoticed.
    backups = []
    for copy in [planned.keep, *planned.delete]:
        backup = _backup_path(backup_dir, root, copy.path)
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(copy.path, backup)
        _fsync_file(backup)
        if _sha256(backup) != hashes[copy.number]:
            detail = f"backup of {copy.path.name} differs; nothing deleted"
            return GroupOutcome(name, "skipped", detail, actions)
        backups.append(backup)
        actions.append(
            {
                "action": "backup",
                "path": str(copy.path),
                "backup": str(backup),
                "sha256": hashes[copy.number],
                "size": copy.size,
                "mtime_ns": copy.mtime_ns,
            }
        )

    # 3. Every copy, the kept one too, must still be what the check saw, now that it is backed up,
    # and the folder must hold no other file of the group's name, such as a newer copy that a sync
    # client added since the check.
    for number, copy in group.copies.items():
        if not _matches(copy, hashes[number]):
            detail = f"{copy.path.name} changed after its backup; nothing deleted"
            return GroupOutcome(name, "skipped", detail, actions)
    unseen = _other_group_files(planned, {copy.path.name for copy in group.copies.values()})
    if unseen:
        detail = f"{', '.join(unseen)} appeared after the check; nothing deleted"
        return GroupOutcome(name, "skipped", detail, actions)

    # 4. Put the backups' folders on disk and the backups on record, so that everything needed to
    # undo the group is there before its first deletion, and then delete from the highest number
    # down, each copy verified right before it goes and recorded right after.
    _flush_backup_folders(backup_dir, backups)
    _append_journal(backup_dir, name, actions)
    for copy in planned.delete:
        if not _matches(copy, hashes[copy.number]):
            detail = f"{copy.path.name} changed before its deletion"
            if _has_deleted(actions):
                return GroupOutcome(name, "stopped", detail, actions)
            return GroupOutcome(name, "skipped", f"{detail}; nothing deleted", actions)
        os.remove(copy.path)
        _record(
            backup_dir,
            name,
            actions,
            {"action": "delete", "path": str(copy.path), "sha256": hashes[copy.number]},
        )

    # 5. Give the kept copy the plain name, wherever a sync client may have moved it.
    found = _find_by_hash(planned, kept_sha)
    if found is None:
        return GroupOutcome(name, "stopped", "the kept copy is no longer found", actions)
    if found == planned.target:
        _record(
            backup_dir,
            name,
            actions,
            {
                "action": "renamed by sync client",
                "from": str(planned.keep.path),
                "to": str(found),
                "sha256": kept_sha,
            },
        )
    else:
        # A link counts as taken, even one whose target is gone. The rename itself refuses a name
        # that is taken in the meantime, because `os.rename` would replace it on Linux and macOS.
        if _exists(planned.target, follow_links=False):
            return GroupOutcome(name, "stopped", "another file took the plain name", actions)
        try:
            _rename_without_replacing(found, planned.target)
            action = "rename"
        except FileExistsError:
            return GroupOutcome(name, "stopped", "another file took the plain name", actions)
        except OSError as error:
            # The sync client may have moved the kept copy itself in the meantime.
            if _find_by_hash(planned, kept_sha) != planned.target:
                return GroupOutcome(
                    name, "stopped", f"renaming failed: {type(error).__name__}: {error}", actions
                )
            action = "renamed by sync client"
        _record(
            backup_dir,
            name,
            actions,
            {"action": action, "from": str(found), "to": str(planned.target), "sha256": kept_sha},
        )

    # 6. The plain name must now hold the kept copy and be the only file of the group's name, so a
    # copy that arrived during the cleanup is not left beside it under a "done".
    if _sha256(planned.target) != kept_sha:
        return GroupOutcome(
            name, "stopped", "the plain file does not match the kept copy", actions
        )
    arrived = _other_group_files(planned, {planned.target.name})
    if arrived:
        detail = f"{', '.join(arrived)} appeared during the cleanup"
        return GroupOutcome(name, "stopped", detail, actions)
    return GroupOutcome(name, "done", f"kept ({planned.keep.number})", actions)


def _record(
    backup_dir: Path, group: str, actions: list[dict[str, object]], action: dict[str, object]
) -> None:
    """Add a performed action to the group's actions and, at once, to the journal.

    The action is in the group's actions even when the journal write fails, because it happened.

    Args:
        backup_dir: The backup folder.
        group: The group's relative path.
        actions: The group's actions so far.
        action: The action that was just performed.

    Raises:
        _RecordError: If the journal cannot be written.
    """
    actions.append(action)
    _append_journal(backup_dir, group, [action])


def _append_journal(backup_dir: Path, group: str, actions: list[dict[str, object]]) -> None:
    """Append actions to the journal at the top of the backup folder and flush them to disk.

    Each action is one line of JSON: the action's own keys after the group's relative path. The
    journal is flushed with `os.fsync`, and so is the backup folder where the system can, so the
    records are on disk when this returns. A line cut short by a crash during its write is the
    only damage that a journal can have.

    Args:
        backup_dir: The backup folder.
        group: The group's relative path.
        actions: The actions to record, in the order they happened.

    Raises:
        _RecordError: If the journal cannot be written or flushed.
    """
    lines = "".join(
        json.dumps({"group": group, **action}, ensure_ascii=False) + "\n" for action in actions
    )
    try:
        with (backup_dir / _JOURNAL).open("a", encoding="utf-8", newline="\n") as journal:
            journal.write(lines)
            journal.flush()
            os.fsync(journal.fileno())
        _fsync_folder(backup_dir)
    except OSError as error:
        raise _RecordError(f"the journal cannot be written: {error}") from error


def _flush_backup_folders(backup_dir: Path, backups: list[Path]) -> None:
    """Flush the folders that hold a group's backups to disk, so that the new names last.

    The backup files were flushed one by one as they were made, by `_fsync_file`.

    Args:
        backup_dir: The backup folder; the flushed folders are the ones from each backup up to it.
        backups: The backup files of one group.
    """
    folders = {
        folder
        for backup in backups
        for folder in backup.parents
        if folder.is_relative_to(backup_dir)
    }
    for folder in sorted(folders):
        _fsync_folder(folder)


def _fsync_file(path: Path) -> None:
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


def _fsync_folder(path: Path) -> None:
    """Flush a folder to disk, so that the names created in it last, where the system can.

    The file flushes carry the data; this only makes new names durable too. Windows cannot open
    a folder for flushing, and some network and FUSE file systems refuse it, so a folder that
    cannot be flushed is left as it is.

    Args:
        path: The folder to flush.
    """
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        _fsync_file(path)


def _backup_path(backup_dir: Path, root: Path, path: Path) -> Path:
    """Return where the backup of a scanned file goes.

    Backups sit under ``files`` in the backup folder and keep their paths relative to the scanned
    folder, so a scanned name such as ``manifest.json`` never reaches the manifest, which stays at
    the top of the backup folder.

    Args:
        backup_dir: The backup folder.
        root: The scanned folder.
        path: The scanned file to back up.

    Returns:
        Path: ``<backup_dir>/files/<path relative to root>``.
    """
    return backup_dir / _BACKUP_FILES / path.relative_to(root)


def _has_deleted(actions: list[dict[str, object]]) -> bool:
    """Return True once a group has deleted a file; a problem after that stops the run.

    Args:
        actions: The group's actions so far.

    Returns:
        bool: Whether `actions` holds a deletion.
    """
    return any(action["action"] == "delete" for action in actions)


def _matches(copy: CopyFile, sha256: str | None) -> bool:
    """Return True if the copy's file has the size, modification time, and hash the check recorded.

    Args:
        copy: The copy as scanned: its path, size, and modification time.
        sha256: The hash recorded by the check.

    Returns:
        bool: False when the file is missing or differs in any of the three.
    """
    try:
        stat = os.stat(copy.path)
    except FileNotFoundError:
        return False
    if stat.st_size != copy.size or stat.st_mtime_ns != copy.mtime_ns:
        return False
    return _sha256(copy.path) == sha256


def _deletion_blocker(planned: PlannedGroup) -> str | None:
    """Say why the group's files cannot be deleted and renamed, before anything is touched.

    On POSIX, deleting and renaming a file need write and search permission on its folder, not
    on the file, so only the group's folder is checked. On Windows, the folder does not
    matter, but every file the group will delete or rename, the kept copy included, must not
    be read-only and must be openable with delete access, which a file that another program
    holds open without sharing delete access is not. The check is made once, so a file that is
    locked after it still fails at its deletion: the group is skipped if nothing was deleted
    yet, and the run stops otherwise.

    Args:
        planned: The group's plan.

    Returns:
        str | None: The reason, or None when nothing stands in the way.
    """
    if sys.platform != "win32":
        folder = planned.report.group.folder
        if os.access(folder, os.W_OK | os.X_OK):
            return None
        return "its folder is not writable"
    for copy in [planned.keep, *planned.delete]:
        name = copy.path.name
        if not os.access(copy.path, os.W_OK):
            return f"{name} is read-only"
        error = _windows_delete_error(copy.path)
        if error == _ERROR_SHARING_VIOLATION:
            return f"{name} is in use by another program"
        if error is not None:
            return f"{name} cannot be deleted or renamed: {ctypes.FormatError(error).strip()}"
    return None


def _plain_name_holder(planned: PlannedGroup) -> str | None:
    """Say what holds the plain name the kept copy will take, before anything is touched.

    A group with a plain file has nothing to check: the plain name is that file, which the
    caller verified and which the cleanup deletes before the rename. A group without one needs
    the name to be free. A folder, a link (a dangling one too) or any other entry there would
    only stop the run at the rename, after the other copies are deleted. The name is looked at
    without following links, so a link counts as taken whatever it points to, and an error
    other than "missing" is not read as "free".

    Args:
        planned: The group's plan.

    Returns:
        str | None: What holds the name, for example ``"the plain name x.md is taken by a
            folder"``, or None when the name is free or is the group's own plain file.

    Raises:
        OSError: If the plain name cannot be looked at for a reason other than "missing"; the
            caller skips the group.
    """
    if 0 in planned.report.group.copies:
        return None
    target = planned.target
    if not _exists(target, follow_links=False):
        return None
    if target.is_symlink() or target.is_junction():
        kind = "a link"
    elif target.is_dir():
        kind = "a folder"
    else:
        kind = "another file"
    return f"the plain name {target.name} is taken by {kind}"


def _windows_delete_error(path: Path) -> int | None:
    """Open a file with delete access, as deleting or renaming it does, and close it at once.

    The handle asks for DELETE access only and allows every kind of sharing, so the probe never
    disturbs another program. It fails when another program holds the file open without
    sharing delete access, which Python's own `open` does. It cannot see the read-only
    attribute: the open works, and only the deletion fails. The reparse-point flag makes a
    link or a sync client's placeholder the thing that is probed, not its target, as in
    `os.remove`, and keeps the probe from downloading the file.

    Args:
        path: The file to probe.

    Returns:
        int | None: None when the file opened, or the Windows error code of the failure.
            Always None off Windows.
    """
    if sys.platform != "win32":
        return None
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
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.CreateFileW(
        str(path),
        _DELETE,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == ctypes.c_void_p(-1).value:  # INVALID_HANDLE_VALUE
        return ctypes.get_last_error()
    kernel32.CloseHandle(handle)
    return None


def _rename_without_replacing(source: Path, target: Path) -> None:
    """Rename a file, failing instead of replacing whatever holds the new name.

    `os.rename` silently replaces an existing file on Linux and macOS, so a file that a sync
    client wrote to the plain name after the caller looked would be lost without a backup. Both
    systems can refuse instead, through `ctypes`: ``renameat2`` with ``RENAME_NOREPLACE`` on Linux
    (glibc 2.28 or later), ``renamex_np`` with ``RENAME_EXCL`` on macOS. Only "the name exists"
    ends the chain; any other failure moves on towards what `os.rename` did before, because the
    errors that a missing function, an old kernel, a seccomp filter or a file system or FUSE
    server without the call or without hard links gives differ by system (``EINVAL``,
    ``ENOSYS``, ``EPERM``, ``ENOTSUP``, ``EOPNOTSUPP``, ``EXDEV``, ``EIO``). So when the C
    library cannot be loaded, lacks the function, or the call fails for any reason but the
    existing name, the file is hard-linked to the new name and the old name removed, which also
    fails when the name exists. When the link fails for any other reason, `os.rename` is all
    that is left, and the caller's look at the name just before is the only guard. Windows keeps
    `os.rename`, which refuses an existing target itself.

    If the link works and removing the old name does not, both names are left and the error
    propagates; the caller stops the group, which loses nothing.

    Args:
        source: The file to rename.
        target: The new name; any entry there, a link whose target is gone included, holds it.

    Raises:
        FileExistsError: If `target` exists, except where the last fallback, a plain `os.rename`
            on Linux and macOS, replaces it because the system has no hard links.
        OSError: For any other failure, as `os.rename` raises it.
    """
    if sys.platform == "win32":
        os.rename(source, target)
        return
    old, new = os.fsencode(source), os.fsencode(target)
    libc: ctypes.CDLL | None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        libc = None  # no function to ask: `getattr(None, name, None)` is None
    arguments: tuple[object, ...]
    if sys.platform == "darwin":
        rename = getattr(libc, "renamex_np", None)
        arguments = (old, new, _RENAME_EXCL)
    else:
        rename = getattr(libc, "renameat2", None)
        arguments = (_AT_FDCWD, old, _AT_FDCWD, new, _RENAME_NOREPLACE)
    if rename is not None:
        if rename(*arguments) == 0:
            return
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError(code, os.strerror(code), str(source), None, str(target))
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        raise
    except OSError:
        os.rename(source, target)
    else:
        os.unlink(source)


def _find_by_hash(planned: PlannedGroup, sha256: str | None) -> Path | None:
    """Find the kept copy after the deletions, by hash, under any of the group's names.

    A sync client may renumber the remaining copy, even into a number the group never had, or
    give it the plain name, once its siblings are gone. The kept copy's own path is checked
    first, then the plain name, then every other copy name of the group in its folder. A
    candidate that cannot be checked or read, because the sync client moved it meanwhile or for
    any other file-system reason, is not here, and the search goes on.

    Args:
        planned: The group's plan.
        sha256: The kept copy's hash.

    Returns:
        Path | None: Where the kept copy is now, or None if no name holds it.
    """
    for path in _kept_copy_candidates(planned):
        try:
            if path.is_file() and _sha256(path) == sha256:
                return path
        except OSError:
            continue
    return None


def _kept_copy_candidates(planned: PlannedGroup) -> list[Path]:
    """List where the kept copy may be after the deletions, most likely place first.

    Args:
        planned: The group's plan.

    Returns:
        list[Path]: The kept copy's own path, the plain name, then every file in the group's
            folder whose name parses as a copy of the group's plain name, under any number, in
            number order. Plain names are compared by `group_key`.
    """
    group = planned.report.group
    try:
        names = os.listdir(group.folder)
    except OSError:
        names = []
    copies = _copy_names(names, group_key(group.plain_name))
    others = [group.folder / name for _number, name in copies]
    candidates: list[Path] = []
    for path in [planned.keep.path, planned.target, *others]:
        if path not in candidates:  # the kept copy's own name is also among the copy names
            candidates.append(path)
    return candidates


def _other_group_files(planned: PlannedGroup, known: set[str]) -> list[str]:
    """List the files in the group's folder that are named like the group but not in `known`.

    A file is named like the group when it is the plain name or a copy of it, under any number,
    compared by `group_key` and `parse_copy_name` as the scan does. Folders do not count, as in
    the scan, so a numbered folder next to the group is no new file. A name that is gone since
    the folder was listed does not count either, but a link whose target is gone does, because it
    holds the name. A name that differs from a known one only in its capitals is that file when
    the file system says they are one file, as on Windows and macOS, so a sync client that
    changes the capitals of a name leaves no new file; where `X.md` and `x.md` are two files, the
    other one counts.

    Args:
        planned: The group's plan.
        known: File names that are expected, such as the names the check recorded. Each is a
            file that exists.

    Returns:
        list[str]: The other names, sorted.

    Raises:
        OSError: If the folder cannot be listed, or a name in it cannot be looked at for a reason
            other than "missing"; the caller skips the group before its first deletion and stops
            the run after it.
    """
    group = planned.report.group
    key = group_key(group.plain_name)
    names = os.listdir(group.folder)
    named = {name for name in names if group_key(name) == key}
    named |= {name for _number, name in _copy_names(names, key)}
    others = []
    for name in sorted(named - known):
        path = group.folder / name
        try:
            is_folder = S_ISDIR(os.stat(path).st_mode)
        except FileNotFoundError:
            # Gone since the listing, unless it is a link whose target is gone: that is a file
            # named like the group, as `_plain_name_holder` counts it.
            if _exists(path, follow_links=False):
                others.append(name)
            continue
        if is_folder:
            continue
        # Requiring the same letters ignoring case keeps a file with another name from passing
        # as a known one on a file system that reports the same inode number for every file.
        if not any(
            other.casefold() == name.casefold() and os.path.samefile(path, group.folder / other)
            for other in known
        ):
            others.append(name)
    return others


def _copy_names(names: list[str], key: str) -> list[tuple[int, str]]:
    """Pick the names that are copies of a group's plain name, under any number, in number order.

    Args:
        names: File names, as listed from one folder.
        key: The group's key, the `group_key` of its plain name.

    Returns:
        list[tuple[int, str]]: ``(copy number, name)`` for every name that parses as a copy of a
            plain name with that key.
    """
    numbered = []
    for name in names:
        parsed = parse_copy_name(name)
        if parsed is not None and group_key(parsed[0]) == key:
            numbered.append((parsed[1], name))
    return sorted(numbered)


def _exists(path: Path, *, follow_links: bool = True) -> bool:
    """Say whether a path exists, letting an error such as a permission error through.

    `Path.exists` returns False for any `OSError` from Python 3.14 on, but only for a missing
    path before that, so a folder that cannot be searched reads as missing on 3.14 and raises
    on 3.12 and 3.13. Statting the path here gives every version the same behavior, and the
    backup folder is refused before the question, whichever version runs the command.

    Args:
        path: The path to look at.
        follow_links: Whether a symbolic link is followed. With False a link exists whether or
            not its target does, so a dangling link counts as taken.

    Returns:
        bool: False when the path, or a folder in its path, is missing or is a file; True
            when it can be stat'ed.

    Raises:
        OSError: For any other file-system error, such as a ``PermissionError``.
    """
    try:
        path.stat(follow_symlinks=follow_links)
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _cannot_check(backup_dir: Path, error: OSError) -> CleanupRefusedError:
    """Build the refusal for a backup folder that a file-system error kept from being checked.

    Args:
        backup_dir: The backup folder.
        error: The file-system error.

    Returns:
        CleanupRefusedError: The refusal, naming the folder and the error.
    """
    return CleanupRefusedError(f"The backup folder cannot be checked: {backup_dir}: {error}")


def _sha256(path: Path) -> str:
    """Return the SHA-256 hex digest of a file, read in chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _write_manifest(backup_dir: Path, manifest: dict[str, object]) -> None:
    """Write `manifest.json` in the backup folder, replacing the previous version.

    The new version is flushed to disk before it replaces the old one, so a crash leaves one of
    the two whole.

    Args:
        backup_dir: The backup folder.
        manifest: The manifest to write.
    """
    path = backup_dir / _MANIFEST
    temporary = path.with_suffix(".json.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(manifest, indent=2, ensure_ascii=False))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
