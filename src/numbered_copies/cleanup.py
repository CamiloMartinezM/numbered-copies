"""Keep the highest-numbered copy or give reviewed documents separate names.

Before changing a group, save verified snapshots of all its copies under ``files``.
Move each older original to ``originals`` with a no-replace rename. Even a write through
an open handle after the move then has a name, separate from the verified snapshot.
The initial manifest maps out the run. The journal records verified backups before
the first move and each move and rename as it happens.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import shutil
import sys
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISDIR, S_ISLNK, S_ISREG
from typing import TYPE_CHECKING, Literal

from numbered_copies import __version__, fileops, keep_all
from numbered_copies.copies import check_nesting, group_key, group_unchanged, parse_copy_name
from numbered_copies.rules import Status, trusted_match

if sys.platform == "win32" or TYPE_CHECKING:
    from ctypes import wintypes

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from numbered_copies.copies import CopyFile
    from numbered_copies.rules import FolderReport, GroupReport

__all__ = [
    "CleanupPlan",
    "CleanupRefusedError",
    "CleanupStoppedError",
    "GroupOutcome",
    "PlannedGroup",
    "apply_cleanup",
    "check_backup_dir",
    "check_cleanup_volume",
    "check_trust_from",
    "copy_verified",
    "default_backup_dir",
    "matches",
    "move_blocker",
    "needs_include_warned",
    "plan_cleanup",
    "rename_without_replacing",
]

# Keep snapshots and originals apart from each other and the records at the top level.
_BACKUP_FILES = "files"
_ORIGINALS = "originals"

# The manifest at the top of the backup folder. A run also reserves the folder by creating it.
_MANIFEST = "manifest.json"

# The journal beside the manifest: one JSON object per line, appended and flushed as the run goes.
_JOURNAL = "journal.jsonl"

_DELETE = 0x0001_0000
_ERROR_SHARING_VIOLATION = 32

# Values for the no-replace rename in `rename_without_replacing`, from the system headers.
_AT_FDCWD = -100  # Linux: paths are relative to the current folder
_RENAME_NOREPLACE = 1  # Linux: `renameat2` flag, fail with EEXIST instead of replacing
_RENAME_EXCL = 0x4  # macOS: `renamex_np` flag, fail with EEXIST instead of replacing


@dataclass(frozen=True)
class PlannedGroup:
    """What the cleanup will do to one group.

    Attributes:
        report: The group's check report; its contents hold the hashes to verify against.
        move: Older originals, from the highest number down to the plain file.
        rename: Each copy that takes a new name, paired with its destination.
    """

    report: GroupReport
    move: list[CopyFile]
    rename: list[tuple[CopyFile, Path]]


@dataclass(frozen=True)
class CleanupPlan:
    """The cleanup selection and the scan it depends on.

    Attributes:
        root: Absolute path of the scanned folder.
        incomplete: Whether any folder could not be listed, allowing only a preview.
        selected: Groups to clean, in scan order.
        flagged: Flagged groups left out by request.
        omitted_warned: Warned groups left out without ``--include-warned``.
        trust_from: Independent tree to keep separate from the backup.
        root_identity: The scan's device and inode, or None for an unverifiable root.
    """

    root: Path
    incomplete: bool
    selected: list[PlannedGroup]
    flagged: list[GroupReport]
    omitted_warned: list[GroupReport]
    trust_from: Path | None
    root_identity: tuple[int, int] | None = None

    def check_root_identity(self) -> None:
        """Require the scanned name to identify the same folder before cleanup.

        Raises:
            CleanupRefusedError: If the folder changed or its identity cannot be verified.
        """
        current = fileops.folder_identity(self.root)
        if self.root_identity is None or current is None:
            raise CleanupRefusedError(
                "Cannot verify the scanned folder's identity. Check folder access and use a "
                "filesystem with stable file IDs, or run clean without --apply."
            )
        if current != self.root_identity:
            raise CleanupRefusedError(
                "The scanned folder's identity changed. Check the folder and scan again."
            )


@dataclass(frozen=True)
class GroupOutcome:
    """What happened to one group.

    Attributes:
        group: The group's relative path.
        status: ``"done"`` on success, ``"skipped"`` if a problem prevented the first move,
            or ``"stopped"`` for a problem after a move. A journal failure ends the run
            even when the group was skipped.
        detail: A short explanation.
        actions: Backups, moves and renames performed. Backup records describe the
            snapshots when first verified, even if a later check skips the group.
    """

    group: str
    status: Literal["done", "skipped", "stopped"]
    detail: str
    actions: list[dict[str, object]] = field(default_factory=list)


class CleanupRefusedError(Exception):
    """The cleanup cannot start safely."""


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
    """The run cannot safely record further progress."""


@dataclass
class _Reservation:
    """The reserved folder and the empty claim or last published manifest."""

    folder: Path
    directory: os.stat_result
    manifest: os.stat_result
    run: ExitStack
    digest: str = hashlib.sha256(b"").hexdigest()

    def check(self, *, contents: bool = False) -> None:
        """Check ownership before writes without rereading the whole plan for every group.

        Args:
            contents: Also verify the published bytes before replacement or recovery advice.

        Raises:
            _RecordError: If the folder or manifest changed or cannot be verified.
        """
        path = self.folder / _MANIFEST
        try:
            fileops.check_folders(self.folder)
            if not os.path.samestat(self.directory, self.folder.lstat()):
                raise OSError("the reserved backup folder was replaced")
            _check_manifest_entry(path, self.manifest)
            if contents:
                if not fileops.digest_matches(path, self.manifest.st_size, self.digest):
                    raise OSError("the contents of manifest.json changed")
                _check_manifest_entry(path, self.manifest)
        except OSError as error:
            raise _RecordError(f"cannot verify the backup folder and manifest: {error}") from error


@dataclass
class _Journal:
    """The journal name and the identity established by this run's first write."""

    backup: _Reservation
    identity: os.stat_result | None = None

    @property
    def path(self) -> Path:
        """Return the published name in this run's reserved folder."""
        return self.backup.folder / _JOURNAL

    def check(self, opened: os.stat_result | None = None) -> None:
        """Check the name before a move and both the name and descriptor before writing.

        Args:
            opened: File opened for the next append, if any.

        Raises:
            _RecordError: If the reservation or journal can no longer be verified.
        """
        self.backup.check()
        try:
            published = self.path.lstat()
        except OSError as error:
            raise _RecordError(f"the journal cannot be written: {error}") from error
        for info in (published, opened):
            if info is not None and (
                not S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or self.identity is None
                or not os.path.samestat(self.identity, info)
            ):
                raise _RecordError(
                    f"the journal was replaced or linked: {self.path}. "
                    "Do not rely on that file for recovery"
                )


def plan_cleanup(
    report: FolderReport, *, skip_flagged: bool, include_warned: bool = False
) -> CleanupPlan:
    """Decide which groups to clean and in which order to move their copies.

    Clear groups and accepted groups are always planned, except an accepted group inside a
    numbered folder; warned groups are planned only on request (`needs_include_warned`).

    Args:
        report: The folder report from `check_folder`.
        skip_flagged: Leave flagged (red) groups out instead of refusing the whole cleanup.
        include_warned: Also clean the groups that need it: warned (yellow) groups that were not
            accepted, and accepted groups inside numbered folders.

    Returns:
        CleanupPlan: The selection and omissions. An incomplete scan or an unverifiable
            root allows only a preview.

    Raises:
        CleanupRefusedError: For an unsafe keep-all request or an unskipped flagged group.
    """
    _check_destinations(report.groups)
    selected = []
    flagged = []
    omitted_warned = []
    for group_report in report.groups:
        if group_report.verdict is Status.RED:
            flagged.append(group_report)
            continue
        if not include_warned and needs_include_warned(group_report):
            omitted_warned.append(group_report)
            continue
        group = group_report.group
        if group_report.keep_all:
            move = []
            rename = [(c, c.separate_path) for c in group.copies.values() if c.number]
        else:
            kept = group.kept
            move = [c for c in reversed(group.copies.values()) if c.number != kept.number]
            rename = [(kept, group.plain_path)]
        selected.append(PlannedGroup(group_report, move, rename))
    if flagged and not skip_flagged:
        raise CleanupRefusedError(_flagged_refusal(flagged, report.scan.root))
    return CleanupPlan(
        root=report.scan.root,
        incomplete=bool(report.scan.unreadable_dirs),
        selected=selected,
        flagged=flagged,
        omitted_warned=omitted_warned,
        trust_from=report.trust_from,
        root_identity=report.scan.root_identity,
    )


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
        while _exists(backup_dir, follow_links=False):
            backup_dir = taken.with_name(f"{taken.name}-{suffix}")
            suffix += 1
    except OSError as error:
        raise _cannot_check(backup_dir, error) from error
    return backup_dir


def check_trust_from(root: Path, trust_from: Path, backup_dir: Path | None = None) -> None:
    """Keep the trusted tree separate from the data and any proposed backup.

    Args:
        root: Scanned folder.
        trust_from: User's read-only folder of intended versions.
        backup_dir: Proposed backup folder, if known.

    Raises:
        CleanupRefusedError: If roots overlap or a path is linked or inaccessible.
    """
    try:
        fileops.check_trusted_tree(root, trust_from, backup_dir)
    except fileops.TrustFromError as error:
        raise CleanupRefusedError(str(error)) from error


def check_cleanup_volume(root: Path) -> None:
    """Refuse the Windows volume signature from the streamed Drive experiment.

    Args:
        root: The folder to clean, possibly reached through an alias.

    Raises:
        CleanupRefusedError: If the volume matches or Windows cannot check it.
    """
    try:
        volume = _windows_volume(root)
        if volume is None:
            return
        mount, label, filesystem = volume
        if (
            label.casefold() == "google drive"
            and filesystem.casefold() == "fat32"
            and mount.stat().st_nlink == 0
        ):
            raise CleanupRefusedError(
                "This volume matches the tested streamed Google Drive setup. Sync can revert "
                "files or change which version a Drive link opens. Even with sync paused, "
                "keep-all can stop between renames. Run clean without --apply and keep an "
                "independent copy outside Drive."
            )
    except (OSError, RuntimeError):
        raise CleanupRefusedError(
            "Cannot check the Windows volume. Check folder access or run clean without --apply."
        ) from None


def check_backup_dir(root: Path, backup_dir: Path) -> None:
    """Refuse a backup folder that cannot take a cleanup of `root`.

    The command runs this before it asks for confirmation, and `apply_cleanup` runs it again
    before it creates anything, so both refuse the same folders.

    Args:
        root: The scanned folder.
        backup_dir: The backup folder; it must be missing or an empty folder outside `root`,
            and when it is missing, the nearest folder above it that exists must be a folder.

    Raises:
        CleanupRefusedError: If `backup_dir` overlaps `root`, is on another filesystem,
            is or lies below a file or link, holds files already or cannot be examined.
    """
    try:
        root_abs = root.resolve()
        for path in (backup_dir, *backup_dir.parents):
            if not _exists(path, follow_links=False):
                continue
            # A dangling link occupies the name even though its target is missing.
            location = path.stat()
            if not S_ISDIR(location.st_mode):
                if path == backup_dir:
                    raise CleanupRefusedError(
                        f"The backup folder must be a folder, not a file: {backup_dir}"
                    )
                raise CleanupRefusedError(
                    f"The backup folder cannot be created below a file: {backup_dir} "
                    f"(the file is {path})"
                )
            if location.st_dev != root_abs.stat().st_dev:
                raise CleanupRefusedError(
                    f"Choose a backup folder on the same filesystem as {root}: {backup_dir}"
                )
            break
        fileops.check_folders(backup_dir, missing_ok=True)
        try:
            fileops.require_separate(root_abs, backup_dir)
        except ValueError as error:
            raise CleanupRefusedError(
                f"The backup folder must lie outside {root}: {backup_dir}"
            ) from error
        if _exists(backup_dir) and any(backup_dir.iterdir()):
            raise CleanupRefusedError(f"The backup folder must be empty: {backup_dir}")
    except (OSError, RuntimeError) as error:
        raise _cannot_check(backup_dir, error) from error


def apply_cleanup(
    plan: CleanupPlan,
    *,
    root: Path,
    backup_dir: Path,
    on_group: Callable[[GroupOutcome], None] | None = None,
) -> list[GroupOutcome]:
    """Clean the planned groups one by one, backing up every copy before moving any.

    After flushing the backup journal entries, verify every snapshot against its
    reviewed size and hash before rechecking the live group and destinations. Check for
    nesting again as files move or change names. These checks do not lock out concurrent writers.
    For keep-all, rename each numbered file in place. Otherwise move older originals
    from the highest number down, verifying each before and after the move. Find the
    kept copy by hash and give it the plain name. Every move and
    rename refuses to replace an existing entry. A problem before the first move skips
    the group. A problem after it stops the run.

    Check the reserved folder and manifest before further backup writes and moves.
    The initial manifest lists the source and destination paths. Create the journal exclusively
    with the first backup records and verify its identity before each change and append.
    Record each successful move and rename before verification. Save outcomes after the first group
    and when the run ends. A manifest or journal failure ends the run. An interruption
    such as Ctrl+C is recorded and then re-raised.

    The backup folder is reserved for this run before anything is written into it: a missing
    folder is created exclusively, and a folder that exists is claimed by creating its
    ``manifest.json`` exclusively. A run that loses either race to another run is refused. So
    is a run whose backup folder cannot be created or claimed, or whose first manifest cannot
    be written: nothing has been copied or moved at that point.

    Args:
        plan: Selection from `plan_cleanup` for a complete scan.
        root: Must match the scanned folder's absolute spelling and filesystem identity,
            even for an empty selection. Backups keep paths relative to it.
        backup_dir: Empty or missing folder outside `root` on the same filesystem, for
            the snapshots, originals and records. No other run may use it.
        on_group: Called with each group's outcome, for progress output. The manifest may
            still show an earlier snapshot at this point.

    Returns:
        list[GroupOutcome]: One outcome per group handled, in plan order.

    Raises:
        CleanupRefusedError: If the cleanup volume, plan or backup folder fails a safety check,
            another run reserves the folder first, or a file-system error stops the run from
            creating the folder or writing the first manifest.
        CleanupStoppedError: If the reservation or journal cannot be verified after a group
            starts, or the journal or manifest cannot be written. The group
            that met the problem is the last outcome, and no later group is touched.
        KeyboardInterrupt: If the run is interrupted, for example with Ctrl+C. The group in
            progress is first recorded in the manifest as ``"stopped"`` with the detail
            ``"interrupted"``. When the manifest cannot be written either, the interrupt is
            still raised, with a note about it. Any other exception that is not an ``OSError``
            is recorded and re-raised the same way.
    """
    if plan.incomplete:
        raise CleanupRefusedError("incomplete scan. Check folder access first.")
    root = root.absolute()
    # Windows Path equality ignores case even in a case-sensitive folder.
    if str(root) != str(plan.root):
        raise CleanupRefusedError("The cleanup root must match the scanned folder.")
    check_cleanup_volume(root)
    plan.check_root_identity()
    _check_destinations([p.report for p in plan.selected])
    if plan.trust_from is not None:
        check_trust_from(root, plan.trust_from, backup_dir)
    try:
        existed = _exists(backup_dir)
    except OSError as error:
        raise _cannot_check(backup_dir, error) from error
    check_backup_dir(root, backup_dir)
    plan.check_root_identity()
    with ExitStack() as run:
        backup = _reserve_backup_dir(backup_dir, existed=existed, run=run)
        return _apply_groups(plan, _Journal(backup), on_group)


def _apply_groups(
    plan: CleanupPlan, journal: _Journal, on_group: Callable[[GroupOutcome], None] | None
) -> list[GroupOutcome]:
    """Write the initial plan, then clean and record groups in the reserved folder.

    Args:
        plan: Checked cleanup plan.
        journal: This run's journal, created only when the first backups are recorded.
        on_group: Optional progress callback.

    Returns:
        Outcomes in plan order.

    Raises:
        CleanupRefusedError: If the first manifest cannot be written.
        CleanupStoppedError: If a later record fails.
        KeyboardInterrupt: After attempting to save progress.
    """
    root = plan.root
    backup = journal.backup
    backup_dir = backup.folder
    recorded: list[dict[str, object]] = []
    manifest: dict[str, object] = {
        "tool": f"numbered-copies {__version__}",
        "root": str(root),
        "backup_dir": str(backup_dir),
        "started": datetime.now(tz=UTC).astimezone().isoformat(timespec="seconds"),
        "plan": [_plan_entry(planned, root, backup_dir) for planned in plan.selected],
        "groups": recorded,
    }
    try:
        _write_manifest(backup, manifest)
    except (_RecordError, OSError) as error:
        # Nothing was copied or moved yet, so the whole run is refused.
        raise CleanupRefusedError(
            f"The manifest cannot be written to the backup folder {backup_dir}: {error}. Nothing "
            "was copied or moved. Use a fresh folder or remove only files you verified "
            "belong to this run."
        ) from error
    outcomes = []
    for planned in plan.selected:
        name = planned.report.group.relative_to(root)
        actions: list[dict[str, object]] = []
        record_failed = False
        try:
            backup.check()
            outcome = _clean_group(
                planned,
                root=root,
                trust_from=plan.trust_from,
                journal=journal,
                actions=actions,
            )
        except (_RecordError, OSError) as error:
            # A lost reservation or journal ends the run even when the group was skipped.
            record_failed = isinstance(error, _RecordError)
            detail = str(error) if record_failed else f"{type(error).__name__}: {error}"
            outcome = GroupOutcome(name, _failure_status(actions), detail, actions)
        except BaseException as interrupt:
            recorded.append(asdict(GroupOutcome(name, "stopped", "interrupted", actions)))
            _save_interrupted_run(journal, manifest, interrupt)
            raise
        outcomes.append(outcome)
        recorded.append(asdict(outcome))
        # The journal already holds the actions. Rewriting the whole plan and all earlier
        # outcomes after every group would make the bytes written grow quadratically.
        problem = outcome.detail if record_failed else None
        manifest_written = False
        if (
            len(outcomes) == 1
            or record_failed
            or outcome.status == "stopped"
            or len(outcomes) == len(plan.selected)
        ):
            try:
                _write_manifest(backup, manifest)
                manifest_written = True
            except (_RecordError, OSError) as error:
                problem = problem or f"the manifest cannot be written: {error}"
            except KeyboardInterrupt as interrupt:
                # Replacement may have succeeded. Do not retry an uncertain publication.
                interrupt.add_note(
                    "Manifest publication interrupted. " + _recovery_guidance(journal)
                )
                raise
        if on_group is not None:
            try:
                on_group(outcome)
            except BaseException as interrupt:
                if manifest_written:
                    interrupt.add_note(_recovery_guidance(journal))
                else:
                    _save_interrupted_run(journal, manifest, interrupt)
                raise
        if problem is not None:
            raise CleanupStoppedError(
                f"At {name}, {problem}. No later group was touched. "
                + _recovery_guidance(
                    journal,
                    outcomes,
                    record_failed=record_failed,
                    manifest_written=manifest_written,
                ),
                outcomes,
            )
        if outcome.status == "stopped":
            break
    return outcomes


def copy_verified(
    source: Path, backup: Path, sha256: str | None, *, expected_size: int | None = None
) -> bool:
    """Create an exclusive snapshot and check its contents after flushing it.

    Args:
        source: The regular file to copy.
        backup: Where to save it, in an existing folder.
        sha256: The expected hash.
        expected_size: If supplied, verify exactly this many saved bytes and check for EOF.

    Returns:
        bool: Whether the saved bytes match the expected hash and any supplied size.

    Raises:
        OSError: If the name is taken or copying, flushing or reading fails.
    """
    _copy_backup(source, backup)
    if expected_size is not None:
        return fileops.digest_matches(backup, expected_size, sha256)
    return _sha256(backup) == sha256


def _windows_volume(root: Path) -> tuple[Path, str, str] | None:
    """Find the volume containing a folder, including through a junction or mapped drive.

    Args:
        root: The folder to clean.

    Returns:
        The volume root, label and filesystem name, or None outside Windows.

    Raises:
        OSError: If Windows cannot resolve the folder or query its volume.
        RuntimeError: If resolving a link loop fails on Python 3.12.
    """
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetVolumePathNameW.restype = wintypes.BOOL
    mount = ctypes.create_unicode_buffer(32768)  # Allow extended-length paths.
    if not kernel32.GetVolumePathNameW(str(root.resolve(strict=True)), mount, len(mount)):
        raise ctypes.WinError(ctypes.get_last_error())

    kernel32.GetVolumeInformationW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.LPDWORD,
        wintypes.LPDWORD,
        wintypes.LPDWORD,
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    kernel32.GetVolumeInformationW.restype = wintypes.BOOL
    label = ctypes.create_unicode_buffer(wintypes.MAX_PATH + 1)
    filesystem = ctypes.create_unicode_buffer(wintypes.MAX_PATH + 1)
    if not kernel32.GetVolumeInformationW(
        mount.value, label, len(label), None, None, None, filesystem, len(filesystem)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return Path(mount.value), label.value, filesystem.value


def _check_destinations(reports: list[GroupReport]) -> None:
    """Check all keep-all destinations before any group can change.

    Args:
        reports: Groups being planned or about to be cleaned.

    Raises:
        CleanupRefusedError: If a destination conflicts or cannot be checked.
    """
    try:
        keep_all.check_destinations(reports)
    except OSError as error:
        raise CleanupRefusedError(f"Cannot use keep-all: {error}") from error


def _save_interrupted_run(
    journal: _Journal, manifest: dict[str, object], interrupt: BaseException
) -> None:
    """Save completed and partial outcomes without masking an interruption.

    Args:
        journal: Journal and reservation for this run.
        manifest: The latest outcomes, including the interrupted group if there was one.
        interrupt: Exception to annotate if the snapshot fails.
    """
    try:
        _write_manifest(journal.backup, manifest)
    except (_RecordError, OSError) as error:
        interrupt.add_note(
            f"manifest.json could not be rewritten after the interruption ({error}). "
            + _recovery_guidance(journal)
        )


def _recovery_guidance(
    journal: _Journal,
    outcomes: list[GroupOutcome] | None = None,
    *,
    record_failed: bool = False,
    manifest_written: bool = False,
) -> str:
    """Say what the backup folder holds when a record could not be written, by cause.

    A recorded backup can be missing or changed by the time the group is skipped.

    Args:
        journal: Journal and reservation for this run.
        outcomes: Groups handled so far, omitted on interruption.
        record_failed: Whether a record failure stopped the group.
        manifest_written: Whether the manifest could be written after the group.

    Returns:
        str: Sentences for the end of the message of `CleanupStoppedError`.
    """
    backup_dir = journal.backup.folder
    if not record_failed and outcomes is not None:
        try:
            journal.check()
        except _RecordError:
            record_failed = True
    try:
        journal.backup.check(contents=True)
    except _RecordError:
        return (
            f"The backup path {backup_dir} is unverified. Keep sync paused. Locate this run's "
            "original backup folder and verify manifest.json and journal.jsonl against the "
            "files before restoring anything."
        )
    text = f"The backup folder is {backup_dir}. "
    if outcomes is None:
        return text + "Verify this run's journal.jsonl and the files for later actions."
    if any(outcome.actions for outcome in outcomes):
        text += (
            "Look in files/ for snapshots, originals/ for moved files and the "
            "source folder for renames. Verify each snapshot against the plan's SHA-256. "
        )
    if manifest_written:
        text += "manifest.json holds the plan and what was done, this group included. "
    else:
        text += "manifest.json holds the plan and an earlier snapshot. "
    if record_failed:
        text += "journal.jsonl may be missing or lack its last lines. "
    else:
        text += (
            "journal.jsonl lists the backups, moves and renames of every group that got as "
            "far as its first move"
        )
        text += ". " if outcomes[-1].status == "skipped" else ", this one included. "
    if outcomes[-1].status == "skipped":
        text += "Cleanup skipped this group before moving any file. "
    return (
        text + "Compare recorded actions with the plan and the files before restoring any backup."
    )


def _flagged_refusal(flagged: list[GroupReport], root: Path) -> str:
    """Explain why flagged groups stop the cleanup and what the user can do about them.

    `--accept` is suggested only when some flagged group can be accepted; groups that fail
    rule 9 cannot be, and are counted.

    Args:
        flagged: The flagged groups; not empty.
        root: Scanned folder, used to identify paths the review file cannot represent.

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
    if not any(group.has_accept_entry(root) for group in flagged):
        return (
            f"{message}. A line separator, a literal backslash in a path or a rule 9 failure "
            "prevents an entry for each group. Review the files or leave them out with "
            "--skip-flagged."
        )
    if blocked:
        message += f" ({blocked} fail{'s' if blocked == 1 else ''} rule 9 and cannot be accepted)"
    return (
        f"{message}. Review {'them' if count != 1 else 'it'}, then accept reviewed groups with "
        "--accept or leave flagged groups out with --skip-flagged."
    )


def _reserve_backup_dir(backup_dir: Path, *, existed: bool, run: ExitStack) -> _Reservation:
    """Reserve the backup folder for this run, so that no other run writes into it.

    Create missing parent folders first, checking for links along the way.
    The folder itself is then created with ``mkdir`` and no ``exist_ok``, so only one
    run creates it. Either way the run then creates ``manifest.json`` exclusively, which
    settles two runs that both found the folder empty. Take the claim's identity from the
    open file so that a later arrival at the same name cannot become our claim.

    Args:
        backup_dir: The backup folder.
        existed: Whether the folder existed when `check_backup_dir` was called; the folder is
            created only when it did not.
        run: Keeps record identities live on POSIX until cleanup ends.

    Returns:
        The folder and exclusive claim to check before publication.

    Raises:
        CleanupRefusedError: If the folder, or its ``manifest.json``, is already there because
            another run was first, or if any other file-system error, such as a vanished or
            read-only folder or a file where a parent folder should be, stops the reservation.
    """
    try:
        if not existed:
            fileops.check_folders(backup_dir.parent, create=True)
        try:
            if not existed:
                backup_dir.mkdir()
            fileops.check_folders(backup_dir)
            if sys.platform == "win32":
                directory = backup_dir.lstat()
            else:
                descriptor = os.open(backup_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                run.callback(os.close, descriptor)
                directory = os.fstat(descriptor)
            with (backup_dir / _MANIFEST).open("xb") as claim:
                identity = _record_identity(claim.fileno(), run)
        except FileExistsError as error:
            raise CleanupRefusedError(
                f"The backup folder is in use by another run: {backup_dir}"
            ) from error
        if not existed:
            fileops.fsync_folder(backup_dir.parent)
        return _Reservation(backup_dir, directory, identity, run)
    except OSError as error:
        raise CleanupRefusedError(
            f"The backup folder cannot be used: {backup_dir}: {error}"
        ) from error


def _plan_entry(planned: PlannedGroup, root: Path, backup_dir: Path) -> dict[str, object]:
    """Describe what the cleanup will do to one group, for the manifest.

    Args:
        planned: The group's plan.
        root: The scanned folder.
        backup_dir: Folder for this run's snapshots, originals and records.

    Returns:
        dict[str, object]: Each copy with its scanned metadata, hash and backup path,
            the moves in order, and either the kept copy and its new name or each rename.
    """
    group = planned.report.group
    files, originals = _backup_folders(backup_dir, root, group.folder)
    entry: dict[str, object] = {
        "group": group.relative_to(root),
        "acceptance": planned.report.acceptance,
        "copies": [
            {
                "number": number,
                "path": str(copy.path),
                "backup": str(files / copy.path.name),
                "size": copy.size,
                "mtime_ns": copy.mtime_ns,
                "sha256": planned.report.contents[number].sha256,
            }
            for number, copy in group.copies.items()
        ],
        "move": [
            {"from": str(copy.path), "to": str(originals / copy.path.name)}
            for copy in planned.move
        ],
    }
    if planned.report.keep_all:
        entry["rename"] = [
            {"from": str(copy.path), "to": str(target)} for copy, target in planned.rename
        ]
    else:
        ((kept, target),) = planned.rename
        entry.update(keep=str(kept.path), target=str(target))
    return entry


def _clean_group(
    planned: PlannedGroup,
    *,
    root: Path,
    trust_from: Path | None,
    journal: _Journal,
    actions: list[dict[str, object]],
) -> GroupOutcome:
    """Back up, move, rename, and verify one group.

    Args:
        planned: The group's plan.
        root: The scanned folder.
        trust_from: Independent tree for rechecking automatic acceptances.
        journal: The journal in the reserved backup folder.
        actions: List the performed actions are appended to, so they survive an exception.

    Returns:
        GroupOutcome: ``"done"``; ``"skipped"`` when a problem is found before the first
            move, so no file of the group was moved; or ``"stopped"`` when one is found
            after it.

    Raises:
        OSError: If copying, moving, or renaming fails in a way not handled here; the
            caller records it as ``"skipped"`` before the first move and as ``"stopped"``
            after it.
        _RecordError: If the reservation or journal fails. The caller ends the run with the group
            ``"skipped"`` before the first move and ``"stopped"`` after it.
    """
    backup_dir = journal.backup.folder
    group = planned.report.group
    name = group.relative_to(root)
    hashes = {number: planned.report.contents[number].sha256 for number in group.copies}
    kept_sha = hashes[group.max_number]

    # 1. Every copy must still be exactly what the check saw, the group must be changeable, and
    # the plain name must be free for the kept copy.
    fileops.check_folders(group.folder)
    for number, copy in group.copies.items():
        if not matches(copy, hashes[number]):
            label = "plain file" if number == 0 else f"({number})"
            return GroupOutcome(name, "skipped", f"{label} changed after the check; untouched")
    renaming = [copy.path for copy, _ in planned.rename]
    blocker = move_blocker(group.folder, renaming + [copy.path for copy in planned.move])
    if not blocker and not planned.report.keep_all:
        blocker = _plain_name_holder(planned)
    if blocker is not None:
        return GroupOutcome(name, "skipped", f"{blocker}; untouched")

    # A group can be on a mount below the scanned root.
    journal.backup.check()
    if group.folder.stat().st_dev != journal.backup.directory.st_dev:
        return GroupOutcome(name, "skipped", "backup is on a different filesystem", actions)

    # 2. Back up every copy, the kept one first, and verify each backup after flushing it.
    files, originals = _backup_folders(backup_dir, root, group.folder)
    fileops.check_folders(files, create=True)
    fileops.check_folders(originals, create=True)
    folders = group.folder, files, originals
    for copy in reversed(group.copies.values()):
        _check_group_folders(folders)
        journal.backup.check()
        backup = files / copy.path.name
        try:
            verified = copy_verified(copy.path, backup, hashes[copy.number])
        except FileExistsError:
            detail = f"backup name already taken: {backup}; nothing moved"
            return GroupOutcome(name, "skipped", detail, actions)
        if not verified:
            detail = f"backup of {copy.path.name} differs; nothing moved"
            return GroupOutcome(name, "skipped", detail, actions)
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

    # Record the backups before rechecking them, even if the group ends up skipped.
    _check_group_folders(folders)
    _flush_backup_folders(backup_dir, files, originals)
    _append_journal(journal, name, actions)

    # 3. Finish reading all snapshots before checking any live copy. A sync client can
    # edit a copy or add a new one during the flushes or these reads.
    for number, copy in group.copies.items():
        fileops.check_folders(files)
        snapshot = files / copy.path.name
        try:
            verified = copy.size is not None and fileops.digest_matches(
                snapshot, copy.size, hashes[number]
            )
        except FileNotFoundError:
            detail = f"backup of {copy.path.name} is missing; nothing moved"
            return GroupOutcome(name, "skipped", detail, actions)
        except OSError as error:
            detail = f"cannot verify backup {snapshot}: {error.strerror or error}; nothing moved"
            return GroupOutcome(name, "skipped", detail, actions)
        if not verified:
            detail = f"backup of {copy.path.name} changed after verification; nothing moved"
            return GroupOutcome(name, "skipped", detail, actions)

    _check_group_folders(folders)
    for number, copy in group.copies.items():
        if not matches(copy, hashes[number]):
            detail = f"{copy.path.name} changed after its backup; nothing moved"
            return GroupOutcome(name, "skipped", detail, actions)
    if planned.report.keep_all:
        return _keep_all(planned, name, journal, actions)
    # Check every destination before the first move. The rename still refuses late arrivals.
    for copy in planned.move:
        original = originals / copy.path.name
        if _exists(original, follow_links=False):
            raise FileExistsError(f"Original name already taken: {original}")
    unseen = _other_group_files(planned, {copy.path.name for copy in group.copies.values()})
    if unseen:
        detail = f"{', '.join(unseen)} appeared after the check; nothing moved"
        return GroupOutcome(name, "skipped", detail, actions)
    # An NTFS short name can take the plain name without appearing in the listing.
    blocker = _plain_name_holder(planned)
    if blocker is not None:
        return GroupOutcome(name, "skipped", f"{blocker}; nothing moved", actions)
    trusted = planned.report.trusted_path
    if trusted is not None and (
        trust_from is None
        or not trusted_match(trust_from, trusted, planned.report)
        or not group_unchanged(group)
    ):
        return GroupOutcome(
            name, "skipped", "trusted file or group changed; nothing moved", actions
        )

    # A rename preserves any other hard links. Check the kept copy too, before moving
    # even the first original, then check each actual source as it moves.
    for copy in group.copies.values():
        fileops.require_single_link(copy.path)

    # 4. Move the actual originals, even when they match. An editor may still hold one open.
    for copy in planned.move:
        original = originals / copy.path.name
        if not matches(copy, hashes[copy.number]):
            detail = f"{copy.path.name} changed before its move"
            status = _failure_status(actions)
            if status == "skipped":
                detail += "; nothing moved"
            return GroupOutcome(name, status, detail, actions)
        _check_group_folders(folders)
        journal.check()
        fileops.require_single_link(copy.path)
        try:
            rename_without_replacing(copy.path, original)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            raise OSError(
                errno.EXDEV, "Choose a backup folder on the same filesystem", str(copy.path)
            ) from error
        _record(
            journal,
            name,
            actions,
            {"action": "move", "from": str(copy.path), "to": str(original)},
        )
        _flush_changed_folders(originals, group.folder)
        _check_group_folders(folders)
        if not matches(copy, hashes[copy.number], path=original):
            detail = (
                f"{copy.path.name} changed during the move. Compare {original} with the verified "
                f"backup at {files / copy.path.name} before restoring."
            )
            return GroupOutcome(name, "stopped", detail, actions)
        fileops.require_single_link(original)
        # A client may have renumbered the kept copy into the vacated slot.
        if (
            _exists(copy.path, follow_links=False)
            and _find_by_hash(planned, kept_sha) != copy.path
        ):
            return GroupOutcome(name, "stopped", f"{copy.path.name} reappeared", actions)
        # The search for the kept copy checks the listing after the last move.
        if copy != planned.move[-1]:
            check_nesting(group, os.listdir(group.folder))

    return _finish_group(planned, name, kept_sha, journal, actions, folders)


def _check_group_folders(folders: tuple[Path, ...]) -> None:
    """Reject links and junctions in the source, snapshots and originals or their ancestors."""
    for folder in folders:
        fileops.check_folders(folder)


def _flush_changed_folders(*folders: Path) -> None:
    """Recheck each changed folder after the journal write before opening it to flush."""
    for folder in folders:
        fileops.check_folders(folder)
        fileops.fsync_folder(folder)


def _keep_all(
    planned: PlannedGroup, name: str, journal: _Journal, actions: list[dict[str, object]]
) -> GroupOutcome:
    """Rename reviewed copies in place and verify the whole group under its new names.

    Args:
        planned: A keep-all group with verified backups.
        name: Relative group path for the journal.
        journal: This run's journal.
        actions: Backups and each completed rename, even if a later step fails.

    Returns:
        GroupOutcome: Done after all files have been verified.

    Raises:
        OSError: If a name or file changed, or a rename or flush failed.
        _RecordError: If a rename could not be journaled.
    """
    group = planned.report.group
    if not group_unchanged(group):
        raise OSError("group changed after backup")
    keep_all.check_names(group)
    for copy, _ in planned.rename:
        fileops.require_single_link(copy.path)
    for copy, target in planned.rename:
        digest = planned.report.contents[copy.number].sha256
        if not matches(copy, digest):
            raise OSError(f"{copy.path.name} changed before its rename")
        journal.check()
        fileops.require_single_link(copy.path)
        rename_without_replacing(copy.path, target)
        _record(
            journal,
            name,
            actions,
            {"action": "rename", "from": str(copy.path), "to": str(target), "sha256": digest},
        )
        fileops.fsync_folder(group.folder)
        keep_all.check_names(group, renamed=copy.number)
        if not matches(copy, digest, path=target):
            raise OSError(f"{target.name} changed during its rename")
        fileops.require_single_link(target)
    # A writer may have edited the plain file or an earlier rename during a later one.
    for number, copy in group.copies.items():
        if not matches(copy, planned.report.contents[number].sha256, path=copy.separate_path):
            raise OSError(f"{copy.separate_path.name} changed during cleanup")
    return GroupOutcome(name, "done", "keep-all", actions)


def _finish_group(
    planned: PlannedGroup,
    name: str,
    kept_sha: str | None,
    journal: _Journal,
    actions: list[dict[str, object]],
    folders: tuple[Path, ...],
) -> GroupOutcome:
    """Find the kept copy, give it the plain name and verify the final group.

    Args:
        planned: The group whose older originals have all moved.
        name: Group path relative to the scanned folder.
        kept_sha: Hash of the kept copy at check time.
        journal: This run's journal.
        actions: Completed actions, including any rename recorded here.
        folders: Source, snapshot and original folders for this group.

    Returns:
        GroupOutcome: Done if only the verified plain file remains, stopped otherwise.

    Raises:
        OSError: If the folder or the resulting plain file cannot be verified or flushed.
        _RecordError: If the rename cannot be recorded.
    """
    ((kept, target),) = planned.rename
    _check_group_folders(folders)
    found = _find_by_hash(planned, kept_sha)
    _check_group_folders(folders)
    if found is None:
        return GroupOutcome(name, "stopped", "the kept copy is no longer found", actions)
    if found == target:
        source = kept.path
        action = "renamed by sync client"
    else:
        source = found
        # A link counts as taken, even one whose target is gone. The rename itself refuses a name
        # that is taken in the meantime, because `os.rename` would replace it on Linux and macOS.
        if _exists(target, follow_links=False):
            return GroupOutcome(name, "stopped", "another file took the plain name", actions)
        journal.check()
        try:
            fileops.require_single_link(found)
            rename_without_replacing(found, target)
            action = "rename"
        except FileExistsError:
            return GroupOutcome(name, "stopped", "another file took the plain name", actions)
        except OSError as error:
            # The sync client may have moved the kept copy itself in the meantime.
            _check_group_folders(folders)
            if _find_by_hash(planned, kept_sha) != target:
                if _exists(target, follow_links=False):
                    return GroupOutcome(
                        name, "stopped", "another file took the plain name", actions
                    )
                return GroupOutcome(
                    name, "stopped", f"renaming failed: {type(error).__name__}: {error}", actions
                )
            action = "renamed by sync client"
    _record(
        journal,
        name,
        actions,
        {"action": action, "from": str(source), "to": str(target), "sha256": kept_sha},
    )
    _flush_changed_folders(target.parent)
    _check_group_folders(folders)

    if _sha256(target) != kept_sha:
        return GroupOutcome(
            name, "stopped", "the plain file does not match the kept copy", actions
        )
    arrived = _other_group_files(planned, {target.name})
    if arrived:
        detail = f"{', '.join(arrived)} appeared during the cleanup"
        return GroupOutcome(name, "stopped", detail, actions)
    fileops.require_single_link(target)
    return GroupOutcome(name, "done", f"kept ({kept.number})", actions)


def _record(
    journal: _Journal, group: str, actions: list[dict[str, object]], action: dict[str, object]
) -> None:
    """Add a performed action to the group's actions and, at once, to the journal.

    The action is in the group's actions even when the journal write fails, because it happened.

    Args:
        journal: This run's journal.
        group: The group's relative path.
        actions: The group's actions so far.
        action: The action that was just performed.

    Raises:
        _RecordError: If the journal cannot be written.
    """
    actions.append(action)
    _append_journal(journal, group, [action])


def _append_journal(journal: _Journal, group: str, actions: list[dict[str, object]]) -> None:
    """Append actions to the journal at the top of the backup folder and flush them to disk.

    Each action is one line of JSON: the action's own keys after the group's relative path. The
    journal is flushed with `os.fsync`, and so is the backup folder where the system can, so the
    records are on disk when this returns. A crash can cut the last line short.

    Args:
        journal: This run's journal.
        group: The group's relative path.
        actions: The actions to record, in the order they happened.

    Raises:
        _RecordError: If the journal cannot be written or flushed.
    """
    try:
        # ASCII JSON escapes round-trip filesystem names that include lone surrogates.
        lines = "".join(json.dumps({"group": group, **action}) + "\n" for action in actions)
        flags = os.O_WRONLY | os.O_APPEND
        if sys.platform == "win32":
            flags |= os.O_BINARY
        else:
            flags |= os.O_NOFOLLOW | os.O_NONBLOCK
        if journal.identity is None:
            journal.backup.check()
            flags |= os.O_CREAT | os.O_EXCL
        else:
            journal.check()
        with os.fdopen(os.open(journal.path, flags, 0o666), "ab") as handle:
            if journal.identity is None:
                journal.identity = _record_identity(handle.fileno(), journal.backup.run)
            journal.check(os.fstat(handle.fileno()))
            handle.write(lines.encode("ascii"))
            handle.flush()
            os.fsync(handle.fileno())
        _flush_changed_folders(journal.backup.folder)
        journal.check()
    except (OSError, TypeError, ValueError, OverflowError) as error:
        raise _RecordError(f"the journal cannot be written: {error}") from error


def _backup_folders(backup_dir: Path, root: Path, folder: Path) -> tuple[Path, Path]:
    """Mirror the group's folder under both snapshot and original trees."""
    relative = folder.relative_to(root)
    return backup_dir / _BACKUP_FILES / relative, backup_dir / _ORIGINALS / relative


def _flush_backup_folders(backup_dir: Path, files: Path, originals: Path) -> None:
    """Flush the group's two folder trees from the bottom up, including the backup folder.

    Args:
        backup_dir: The run's backup folder.
        files: The group's verified snapshots live here.
        originals: The older originals will move here.

    Raises:
        OSError: If a supported directory flush fails.
    """
    for tree in (files, originals):
        folder = tree
        while folder != backup_dir:
            fileops.fsync_folder(folder)
            folder = folder.parent
    fileops.fsync_folder(backup_dir)


def _copy_backup(source: Path, backup: Path) -> None:
    """Copy and flush a new snapshot, preserving the source's metadata.

    An NTFS short name or the backup volume's spelling rules can make two paths refer to
    one file. Opening exclusively keeps an earlier verified backup intact in that case.
    Flush through the original binary handle. On Windows, copying the read-only attribute
    can prevent reopening a snapshot with the write access needed by fsync.

    Args:
        source: The scanned file.
        backup: Its destination under the backup folder.

    Raises:
        FileExistsError: If any entry already holds the backup name.
        OSError: If the file or its metadata cannot be copied or flushed.
    """
    with fileops.open_regular_file(source) as original, backup.open("xb") as destination:
        shutil.copyfileobj(original, destination)
        destination.flush()
        shutil.copystat(source, backup)
        os.fsync(destination.fileno())


def _failure_status(actions: list[dict[str, object]]) -> Literal["skipped", "stopped"]:
    """Classify a failure by whether a source file has moved or changed names.

    Args:
        actions: The group's verified backups followed by any moves and renames.

    Returns:
        "skipped" before the first move or rename and "stopped" after it.
    """
    if actions and actions[-1]["action"] != "backup":
        return "stopped"
    return "skipped"


def matches(
    copy: CopyFile, sha256: str | None, *, path: Path | None = None, bounded: bool = False
) -> bool:
    """Return True if the copy's file has the size, modification time, and hash the check recorded.

    Args:
        copy: The copy as scanned: its path, size, and modification time.
        sha256: The hash recorded by the check.
        path: Alternate location of the file. Defaults to the scanned path.
        bounded: Limit the read to the scanned size plus one byte to detect growth.

    Returns:
        bool: False for a missing or non-regular file or a difference in any of the three.

    Raises:
        OSError: If checking the entry or reading the file fails for another reason.
    """
    path = path or copy.path
    try:
        info = path.lstat()
        if (
            not S_ISREG(info.st_mode)
            or copy.size is None
            or info.st_size != copy.size
            or info.st_mtime_ns != copy.mtime_ns
        ):
            return False
        if bounded:
            return fileops.digest_matches(path, copy.size, sha256)
        return _sha256(path) == sha256
    except FileNotFoundError:
        return False


def move_blocker(folder: Path, paths: list[Path]) -> str | None:
    """Say why files cannot be moved and renamed, before anything is touched.

    POSIX needs write and search permission on the folder. Windows needs delete access
    to each file, which can fail if it is read-only or open without delete sharing.

    Args:
        folder: The folder whose entries will change.
        paths: The files to move out of the folder or rename.

    Returns:
        str | None: The reason, or None when nothing stands in the way.
    """
    if sys.platform != "win32":
        if os.access(folder, os.W_OK | os.X_OK):
            return None
        return "its folder is not writable"
    for path in paths:
        name = path.name
        if not os.access(path, os.W_OK):
            return f"{name} is read-only"
        try:
            handle = fileops.windows_open(path, _DELETE)
        except OSError as error:
            if error.winerror == _ERROR_SHARING_VIOLATION:
                return f"{name} is in use by another program"
            return f"{name} cannot be moved or renamed: {error}"
        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
    return None


def _plain_name_holder(planned: PlannedGroup) -> str | None:
    """Say what holds the plain name before backup and again before the first move.

    A group with a plain file has nothing to check: the plain name is that file, which the
    caller verified and which the cleanup moves before the rename. A group without one needs
    the name to be free. A folder, a link (a dangling one too) or any other entry there would
    only stop the run at the rename, after the other copies are moved. The name is looked at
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
    target = planned.report.group.plain_path
    try:
        mode = target.stat(follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None
    if S_ISLNK(mode) or target.is_junction():
        kind = "a link"
    elif S_ISDIR(mode):
        kind = "a folder"
    else:
        kind = "another file"
    return f"the plain name {target.name} is taken by {kind}"


def rename_without_replacing(source: Path, target: Path) -> None:
    """Move a file only if the system can reserve the destination atomically.

    A plain POSIX rename can overwrite an arrival. Linking and then unlinking the source
    can delete a different file if the source is replaced between those two operations.

    Args:
        source: An older original or the kept copy.
        target: Its new name.

    Raises:
        FileExistsError: If another entry took the destination name.
        OSError: If the exclusive rename is unavailable or fails.
    """
    if sys.platform == "win32":
        os.rename(source, target)
        return
    old, new = os.fsencode(source), os.fsencode(target)
    libc = ctypes.CDLL(None, use_errno=True)
    arguments: tuple[object, ...]
    if sys.platform == "darwin":
        rename = getattr(libc, "renamex_np", None)
        arguments = (old, new, _RENAME_EXCL)
    elif sys.platform == "linux":
        rename = getattr(libc, "renameat2", None)
        arguments = (_AT_FDCWD, old, _AT_FDCWD, new, _RENAME_NOREPLACE)
    else:
        rename = None
    if rename is None:
        raise OSError(errno.ENOSYS, "atomic no-replace rename unavailable", str(source))
    if rename(*arguments) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(source), None, str(target))


def _find_by_hash(planned: PlannedGroup, sha256: str | None) -> Path | None:
    """Find the kept copy after the moves, by hash, under any of the group's names.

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

    Raises:
        OSError: If the group is nested or the folder cannot be checked for nesting.
    """
    for path in _kept_copy_candidates(planned):
        try:
            if _sha256(path) == sha256:
                return path
        except OSError:
            continue
    return None


def _kept_copy_candidates(planned: PlannedGroup) -> Iterator[Path]:
    """Yield possible paths for the kept copy after a fresh nesting check.

    Args:
        planned: The group's plan.

    Yields:
        Path: The kept copy's own path, then the plain name. Only if both fail, parse the
        same listing for other copies of this group and try them in number order.

    Raises:
        OSError: If the group is nested or the folder cannot be checked for nesting.
    """
    group = planned.report.group
    names = os.listdir(group.folder)
    check_nesting(group, names)
    expected = (group.kept.path, group.plain_path)
    yield from expected

    seen = set(expected)
    for _number, name in _copy_names(names, group_key(group.plain_name)):
        path = group.folder / name
        if path not in seen:
            seen.add(path)
            yield path


def _other_group_files(planned: PlannedGroup, known: set[str]) -> list[str]:
    """List the files in the group's folder that are named like the group but not in `known`.

    A file is named like the group when it is the plain name or a copy of it, under any number,
    compared by `group_key` and `parse_copy_name` as the scan does. Folders do not count, as in
    the scan, so a numbered folder next to the group is no new file. A name that is gone since
    the folder was listed does not count either, but a link whose target is gone does, because it
    holds the name. A directory link or a folder at the plain name also holds that name.
    A spelling change counts only if the old spelling is absent and both paths identify the
    same file, as on Windows and macOS, so a sync client that
    changes the capitals of a name leaves no new file; where `X.md` and `x.md` are two files, the
    other one counts.

    Args:
        planned: The group's plan.
        known: File names that are expected, such as the names the check recorded. Each is a
            file that exists.

    Returns:
        list[str]: The other names, sorted.

    Raises:
        OSError: If the group is nested, the folder cannot be listed, or a name cannot be
            checked for a reason other than "missing". The caller skips the group before
            its first move and stops the run after it.
    """
    group = planned.report.group
    key = group_key(group.plain_name)
    names = os.listdir(group.folder)
    named = {name for name in names if group_key(name) == key}
    named |= {name for _number, name in _copy_names(names, key)}
    others = []
    missing = {name.casefold(): name for name in known - named}
    for name in sorted(named - known):
        path = group.folder / name
        try:
            entry = os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if S_ISDIR(entry.st_mode) and not path.is_junction() and group_key(name) != key:
            continue
        # A change in capitals replaces one spelling in the listing. Two listed names
        # count separately even if both are hard links to the same file.
        other = missing.pop(name.casefold(), None)
        if other is None or not os.path.samefile(path, group.folder / other):
            others.append(name)
    if not others:
        check_nesting(group, names)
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


def _cannot_check(backup_dir: Path, error: OSError | RuntimeError) -> CleanupRefusedError:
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
    with fileops.open_regular_file(path) as handle:
        return fileops.hash_stream(handle)


def _record_identity(descriptor: int, run: ExitStack) -> os.stat_result:
    """Return the open file's identity and prevent inode reuse after unlink on POSIX."""
    # On Windows an open handle would prevent renaming the backup folder between writes.
    if sys.platform != "win32":
        run.callback(os.close, os.dup(descriptor))
    return os.fstat(descriptor)


def _check_manifest_entry(path: Path, expected: os.stat_result) -> None:
    """Require the same single-link regular file, size and modification time."""
    entry = path.lstat()
    if (
        not S_ISREG(entry.st_mode)
        or entry.st_nlink != 1
        or not os.path.samestat(expected, entry)
        or entry.st_size != expected.st_size
        or entry.st_mtime_ns != expected.st_mtime_ns
    ):
        raise OSError(f"Manifest entry changed: {path}")


def _write_manifest(backup: _Reservation, manifest: dict[str, object]) -> None:
    """Write `manifest.json` in the backup folder, replacing the previous version.

    Create a fresh temporary file for each version. Flush it and recheck its identity
    before replacing the previous snapshot. Leave an occupied name untouched.

    Args:
        backup: Folder and manifest reserved by this run.
        manifest: The manifest to write.

    Raises:
        _RecordError: If the reservation can no longer be verified.
        OSError: If the temporary name is taken or changes, or the manifest cannot be
            encoded, written, flushed or installed.
    """
    path = backup.folder / _MANIFEST
    temporary = path.with_suffix(".json.tmp")
    try:
        contents = json.dumps(manifest, indent=2).replace("\n", os.linesep).encode("ascii")
    except (TypeError, ValueError, OverflowError) as error:
        raise OSError(f"cannot encode the manifest: {error}") from error
    backup.check()
    with temporary.open("xb") as handle:
        handle.write(contents)
        handle.flush()
        os.fsync(handle.fileno())
        written = _record_identity(handle.fileno(), backup.run)
    backup.check(contents=True)
    _check_manifest_entry(temporary, written)
    os.replace(temporary, path)
    backup.manifest = written
    backup.digest = hashlib.sha256(contents).hexdigest()
    backup.check()
