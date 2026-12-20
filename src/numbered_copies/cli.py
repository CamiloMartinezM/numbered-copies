"""Command line for scanning, checking, cleaning and comparing local folders.

`scan` lists the groups from metadata alone. `check` reads every copy, evaluates the ten
rules, and exits with 0, 1, or 2 for a green, yellow, or red folder. `clean` runs the same
check, prints what it would do, and changes files only with ``--apply``.
`compare` reports possible reverts and can restore explicitly reviewed notes.
`review-trash` checks local evidence for returning or missing notes.
`merge-folders` brings one numbered folder into its plain sibling for review.
"""

from __future__ import annotations

import ctypes
import difflib
import io
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import TYPE_CHECKING, Annotated

from cyclopts import App, Parameter
from rich.console import Console
from rich.markup import escape
from rich.progress import Progress
from rich.prompt import Confirm
from rich.table import Table
from rich.text import Text

from numbered_copies import __version__, fileops, keep_all
from numbered_copies import review_trash as trash
from numbered_copies.cleanup import (
    CleanupPlan,
    CleanupRefusedError,
    CleanupStoppedError,
    GroupOutcome,
    PlannedGroup,
    apply_cleanup,
    check_backup_dir,
    check_cleanup_volume,
    check_trust_from,
    default_backup_dir,
    needs_include_warned,
    plan_cleanup,
)
from numbered_copies.compare import apply_restore, compare_folders, plan_restore
from numbered_copies.copies import CopyFile, Group, ScanResult, scan_folder
from numbered_copies.files import format_size_bytes
from numbered_copies.merge import apply_merge, plan_merge
from numbered_copies.rules import (
    FLAGGED_HEADER,
    RULES,
    FolderReport,
    GroupReport,
    Status,
    check_folder,
    copy_label,
    flagged_report,
    format_time,
    read_accept_file,
)

if TYPE_CHECKING:
    from rich.console import JustifyMethod

    from numbered_copies.rules import Review

__all__ = ["app", "check", "clean", "compare", "main", "merge_folders", "review_trash", "scan"]

_console = Console(highlight=False)

app = App(
    name="numbered-copies",
    help=(
        "Find numbered copies such as 'name (1).ext' left by sync clients, check whether the "
        "highest-numbered copy is clearly the one to keep, and clean up safely. "
        "Compare a vault with a local mirror and review local trash evidence before cleanup."
    ),
    version=__version__,
    default_parameter=Parameter(negative=()),
)

# How a status shows in tables and in the verdict line.
_MARK = {
    Status.GREEN: "[green]●[/]",
    Status.YELLOW: "[yellow]●[/]",
    Status.RED: "[red]●[/]",
    Status.NA: "[dim]-[/]",
}
_WORD = {
    Status.GREEN: "[bold green]● GREEN[/]",
    Status.YELLOW: "[bold yellow]● YELLOW[/]",
    Status.RED: "[bold red]● RED[/]",
}
_JSON_VERDICTS = ("green", "yellow", "red")
_JSON_STATUSES = (*_JSON_VERDICTS, "na")
_DIFF_LINES = 40
# Most paths one list under the summary shows before it ends with "and N more".
_PATH_LIST_LIMIT = 20
_KEEP_ALL_RECOVERY = (
    "Keep sync paused. For keep-all, check both names in the source folder for each "
    "rename in this run's verified manifest.json, even if journal.jsonl lacks the last "
    "change. Verify the snapshots in files/ against the plan before restoring anything."
)


@dataclass(frozen=True)
class _ReportOutput:
    """A validated report destination and the file to recheck, if one existed."""

    option: str
    path: Path
    previous: os.stat_result | None
    trust_from: Path | None


def _validate_source(_type: type[Path], folder: Path) -> None:
    """Check the original components before the command collapses parent steps.

    The usual existence check would already follow a link to inspect its target.

    Args:
        _type: Argument type supplied by Cyclopts.
        folder: Source as supplied to scan, check or clean.

    Raises:
        ValueError: If any component is missing, linked or inaccessible.
    """
    try:
        fileops.check_folders(folder.absolute())
    except OSError as error:
        raise ValueError(str(error)) from error


_ExistingFolder = Annotated[Path, Parameter(validator=_validate_source)]
_TrustFrom = Annotated[Path | None, Parameter(metavar="FOLDER")]
# One value per flag, so a folder argument after the option is never taken as a pattern.
_ExcludeDirs = Annotated[list[str] | None, Parameter(name="--exclude-dir", consume_multiple=False)]


@app.command
def scan(folder: _ExistingFolder, /, *, exclude_dir: _ExcludeDirs = None) -> int:
    """List the groups of numbered copies from file metadata, without reading any file.

    Exits with 1 when a folder could not be listed, so groups may be missing from the list,
    and with 0 otherwise.

    Args:
        folder: Folder to scan.
        exclude_dir: Folder name or glob pattern to skip with everything below it; repeat it
            for more.

    Returns:
        int: 0, or 1 when a folder could not be listed, so groups may be missing from the list.
    """
    root = Path(os.path.abspath(folder))
    result = scan_folder(root, exclude_dirs=exclude_dir or ())
    _print_scan_summary(result)
    _print_scan_lists(result)
    table = Table(title=f"{len(result.groups)} groups", title_justify="left")
    table.add_column("Group")
    table.add_column("Copies (size, modified)")
    table.add_column("Newest", justify="center")
    for group in result.groups:
        kept_number = group.max_number
        lines = [_copy_line(copy, group, kept_number) for copy in group.all_copies]
        table.add_row(escape(group.relative_to(root)), "\n".join(lines), _newest_label(group))
    _console.print(table)
    return 1 if result.unreadable_dirs else 0


@app.command
def check(
    folder: _ExistingFolder,
    /,
    *,
    exclude_dir: _ExcludeDirs = None,
    accept: Path | None = None,
    trust_from: _TrustFrom = None,
    json_path: Annotated[Path | None, Parameter(name="--json")] = None,
    write_flagged_to: Annotated[Path | None, Parameter(name="--write-flagged")] = None,
    diff: bool = False,
) -> int:
    """Read every copy, check the ten rules, and show each as green, yellow, or red.

    Exits with 0 for green, 1 for yellow and 2 for red. A folder that could not be listed
    makes rule 10 yellow and blocks cleanup.

    Report paths must be distinct from one another and from --accept. Only empty files and
    previous reports of the same kind can be overwritten. All entries in a flagged report
    must still be commented out.
    An unusable path or accept file exits 2 before scanning. A write failure after the
    verdict stops at the first failed write and exits 2. JSON is written first.

    Args:
        folder: Folder to check.
        exclude_dir: Folder name or glob pattern to skip with everything below it; repeat it
            for more.
        accept: Review file from --write-flagged. Uncomment entries to keep (max), or
            use `keep-all <fingerprint>  <relative path>` for separate documents.
            Use / as the directory separator. Only Windows accepts backslashes.
            A stale or unsafe keep-all request blocks cleanup.
        trust_from: Independent local folder of intended versions. Accept content differences
            on a complete ladder when the same relative plain file matches the strictly
            newest kept copy by SHA-256.
            Pause sync. Keep reports outside this read-only tree.
        json_path: Write metadata for every copy and SHA-256 for each checked file as JSON.
        write_flagged_to: List flagged groups with reasons and commented-out accept entries.
            No entry for rule 9 failures, line separators in relative paths, or literal
            backslashes in names on Linux and macOS.
        diff: Show line differences between the kept copy and the others for warned and
            flagged text groups.

    Returns:
        int: 0 for green, 1 for yellow, 2 for red (also when the accept file cannot be read or
            is malformed, an output path is a folder or has no parent folder, or a report
            cannot be written).
    """
    root = Path(os.path.abspath(folder))
    trust_from = trust_from.absolute() if trust_from else None
    accepted = _check_inputs(folder, accept, trust_from)
    if accepted is None:
        return 2
    outputs = _check_outputs(
        {"--json": json_path, "--write-flagged": write_flagged_to}, accept, trust_from
    )
    if outputs is None:
        return 2
    report = _check(root, exclude_dir, accepted, trust_from, diff=diff)
    if report is None:
        return 2
    try:
        keep_all.check_destinations(report.groups)
    except OSError as error:
        _console.print(Text(f"Cannot use keep-all: {error}"))
        return 2
    _print_report(report, diff=diff, include_warned=False)
    for output in outputs:
        path = escape(str(output.path))
        try:
            if output.option == "--json":
                text = json.dumps(_report_json(report), indent=2, ensure_ascii=False)
                message = f"Report written to {path}"
                # Keep Unicode readable and escape lone surrogates as JSON \uXXXX.
                errors = "backslashreplace"
            else:
                text, message = _flagged_output(report, path)
                errors = "strict"  # Review entries must name paths exactly.
            _write_report(output, text, errors=errors)
        except (OSError, ValueError) as error:
            _console.print(
                f"[bold red]Cannot write {output.option}:[/] {path}: {escape(str(error))}"
            )
            return 2
        _console.print(message)
    return int(report.verdict)


@app.command
def clean(
    folder: _ExistingFolder,
    /,
    *,
    exclude_dir: _ExcludeDirs = None,
    accept: Path | None = None,
    trust_from: _TrustFrom = None,
    skip_flagged: bool = False,
    include_warned: bool = False,
    apply: bool = False,
    yes: bool = False,
    backup_dir: Path | None = None,
) -> int:
    """Preview cleanup or apply it with --apply. By default keep the highest-numbered copy.

    If any folder could not be listed, a dry run shows a partial plan unless a flagged
    group blocks it. With --apply, an incomplete scan always stops cleanup before
    confirmation or backup, even when there are no groups. Cleanup also requires
    the folder's identity to stay verifiable and unchanged from scan to backup.

    On Windows, --apply exits 2 if the volume matches the tested streamed Google Drive
    setup or cannot be checked. This includes keep-all. Detection is limited. Use a
    dry run on streamed Drive even with sync paused.

    Clear and accepted groups are cleaned; warned groups, and accepted groups inside numbered
    folders, only with --include-warned. Any flagged (red) group stops the cleanup unless
    --skip-flagged leaves flagged groups out.
    In the backup folder, clean saves a verified snapshot of every copy under files/
    and moves older files to originals/ on the same filesystem. Allow space for both.
    The plan in manifest.json and the actions in journal.jsonl help you recover after
    an interruption. If a moved file differs, clean stops and keeps both versions.

    Exits with 0 when done or after a complete dry run, 1 for a partial dry run, cancellation
    or a skipped group, 2 when refused before anything changed (an incomplete scan with
    --apply, a flagged group, an accept file that cannot be used, or a backup folder that
    is unusable, for example inside FOLDER, not empty, a file, below a file, or one that
    cannot be created), 3 when the run stopped part-way, also when its manifest or journal
    could not be written, and 130 when it was interrupted with Ctrl+C.

    Args:
        folder: Folder to clean.
        exclude_dir: Folder name or glob pattern to skip with everything below it; repeat it
            for more.
        accept: Review file from --write-flagged. Uncomment an entry to keep (max).
            Use `keep-all <fingerprint>  <relative path>` to leave the plain file in
            place and rename each numbered file, e.g. note (2).md to note - 2.md.
            Use / as the directory separator. Only Windows accepts backslashes.
            Pause sync. Stale decisions or unsafe names block keep-all cleanup.
        trust_from: Independent local folder of intended versions. Accept content differences
            on a complete ladder when the same relative plain file matches the strictly
            newest kept copy by SHA-256.
            Pause sync. Keep backups outside this read-only tree.
        skip_flagged: Clean the groups that are not flagged and leave flagged ones untouched.
        include_warned: Also clean warned (yellow) groups that were not accepted, and accepted
            groups inside numbered folders.
        apply: Back up all copies, move older originals and rename kept copies.
        yes: Do not ask for confirmation before applying.
        backup_dir: Empty or missing folder outside FOLDER on the same filesystem.
            The default is
            `~/numbered-copies-backups/<folder name>-<YYYYmmdd-HHMMSS>`.
            Adds -2, -3, ... when that name is taken.

    Returns:
        int: 0 when done or after a complete dry run, 1 for a partial dry run, cancellation
            or a skipped group, 2 when refused (including --apply after an incomplete scan),
            3 when the run stopped part-way, 130 when interrupted with Ctrl+C.
    """
    root = Path(os.path.abspath(folder))
    try:
        if apply:
            check_cleanup_volume(root)
        if backup_dir is not None:
            backup_dir = _backup_path(backup_dir)
    except (CleanupRefusedError, ValueError) as error:
        _console.print(f"[bold red]Not cleaning:[/] {escape(str(error))}")
        return 2
    trust_from = trust_from.absolute() if trust_from else None
    accepted = _check_inputs(folder, accept, trust_from, backup_dir)
    if accepted is None:
        return 2
    report = _check(root, exclude_dir, accepted, trust_from)
    if report is None:
        return 2
    _print_report(report, diff=False, include_warned=include_warned)
    if apply and report.scan.unreadable_dirs:
        _console.print("[bold red]Not cleaning:[/] incomplete scan. Check folder access first.")
        return 2
    try:
        plan = plan_cleanup(report, skip_flagged=skip_flagged, include_warned=include_warned)
        if apply:
            plan.check_root_identity()
    except CleanupRefusedError as error:
        _console.print(f"[bold red]Not cleaning:[/] {escape(str(error))}")
        return 2
    _print_plan(plan)
    if plan.incomplete:
        _console.print("[bold]Dry run:[/] nothing was changed. Check folder access and retry.")
        return 1
    if not plan.selected:
        _console.print("Nothing to clean.")
        return 0
    if not apply:
        _console.print("[bold]Dry run:[/] nothing was changed. Add --apply to clean these groups.")
        return 0

    try:
        backup = backup_dir or default_backup_dir(root, datetime.now(tz=UTC).astimezone())
        if trust_from is not None:
            check_trust_from(root, trust_from, backup)
        check_backup_dir(root, backup)
    except CleanupRefusedError as error:
        _console.print(f"[bold red]Not cleaning:[/] {escape(str(error))}")
        return 2
    question = f"Backup folder: {escape(str(backup))}\n{_plan_summary(plan.selected)}. Proceed?"
    if not yes and not _confirm(question):
        _console.print("Cancelled; nothing was changed.")
        return 1
    has_keep_all = any(p.report.keep_all for p in plan.selected)
    try:
        with Progress(console=_console, transient=True) as progress:
            task = progress.add_task("Cleaning", total=len(plan.selected))
            outcomes = apply_cleanup(
                plan,
                root=root,
                backup_dir=backup,
                on_group=lambda _outcome: progress.advance(task),
            )
    except CleanupRefusedError as error:
        _console.print(f"[bold red]Not cleaning:[/] {escape(str(error))}")
        return 2
    except CleanupStoppedError as error:
        _print_outcomes(error.outcomes)
        _console.print(f"[bold red]Stopped:[/] {escape(str(error))}")
        if has_keep_all:
            _console.print(_KEEP_ALL_RECOVERY)
        return 3
    except KeyboardInterrupt as interrupt:
        # Caught here because cyclopts turns an interrupt into a bare exit 130, which would drop
        # the notes that `apply_cleanup` attached, such as a manifest that could not be rewritten.
        _console.print(
            "[bold red]Interrupted:[/] a group that was being cleaned may be half done. "
            f"Requested backup folder: {escape(str(backup))}"
        )
        if has_keep_all:
            _console.print(_KEEP_ALL_RECOVERY)
        for note in getattr(interrupt, "__notes__", []):
            _console.print(escape(note))
        return 130
    _print_outcomes(outcomes)
    _console.print(f"Backups, originals and records: {escape(str(backup))}")
    statuses = {o.status for o in outcomes}
    if "stopped" in statuses:
        if has_keep_all:
            _console.print(_KEEP_ALL_RECOVERY)
        return 3
    if "skipped" in statuses:
        return 1
    return 0


@app.command
def compare(
    vault: Path,
    mirror: Path,
    /,
    *,
    restore: Annotated[list[str] | None, Parameter(consume_multiple=False)] = None,
    apply: bool = False,
    backup_dir: Path | None = None,
    yes: bool = False,
) -> int:
    """Compare local Markdown notes with mirror groups before cleaning the mirror.

    Pause sync and close editors first. A match to an older copy is a possible revert.
    Review each note before selecting it. Times alone never permit a restore.
    Preview by default. The mirror stays unchanged.

    Exits 0 on completion, 1 for an incomplete report or cancellation, 2 on refusal,
    3 if a restore stops and 130 on interruption.

    Args:
        vault: Folder containing the live notes.
        mirror: Separate local folder containing numbered copies.
        restore: Exact relative vault path to restore from the kept copy. Repeat per note.
        apply: Restore the selected notes, keeping snapshots and moved originals.
        backup_dir: Empty or missing folder outside both trees on the vault's filesystem.
            Required with --apply.
        yes: Skip the confirmation prompt for --apply.

    Returns:
        int: The report or restore exit code.
    """
    vault, mirror = vault.absolute(), mirror.absolute()
    try:
        backup = _backup_path(backup_dir) if backup_dir else None
        if apply and (not restore or backup is None):
            raise ValueError("--apply requires --restore and --backup-dir.")
        findings = compare_folders(vault, mirror)
        for finding in findings:
            detail = f" ({finding.detail})" if finding.detail else ""
            _print_line(f"{finding.status}  {finding.path}{detail}")
        if not restore:
            _console.print(f"Read-only comparison. {len(findings)} result(s).")
            return int(any(f.incomplete for f in findings))
        plan = plan_restore(findings, restore, vault, mirror, backup)
    except (OSError, ValueError, CleanupRefusedError) as error:
        _console.print(Text(f"Refused: {error}"))
        return 2
    for item in plan:
        name = item.note.path.relative_to(vault).as_posix()
        source = item.group.kept.path.relative_to(mirror).as_posix()
        _print_line(f"Restore {name} from {source}")
        for warning in item.warnings:
            _print_line(f"  Warning for {name} (rule {warning.rule}): {warning.detail}")
    if not apply:
        _console.print("Dry run. Nothing changed. Add --apply and --backup-dir to restore.")
        return 0
    assert backup is not None
    question = f"Backup folder: {escape(str(backup))}\nRestore {len(plan)} note(s). Proceed?"
    if not yes and not _confirm(question):
        _console.print("Cancelled. Nothing changed.")
        return 1
    try:
        apply_restore(plan, vault, mirror, backup)
    except (OSError, ValueError, CleanupRefusedError, KeyboardInterrupt) as error:
        interrupted = isinstance(error, KeyboardInterrupt)
        reason = "Interrupted" if interrupted else f"Stopped: {error}"
        _console.print(
            Text(
                f"{reason}. Keep sync paused. Check the vault and {backup} "
                "for manifest.json, originals/, files/ and staged/ before retrying."
            )
        )
        return 130 if interrupted else 3
    _console.print(Text(f"Restored {len(plan)} note(s). Recovery files: {backup}"))
    return 0


@app.command
def review_trash(
    vault: Path,
    mirror: Path,
    /,
    *,
    sync_plans: Path | None = None,
    drive_trash: Path | None = None,
    quarantine: str | None = None,
    restore: str | None = None,
    sha256: str | None = None,
    download: Path | None = None,
    apply: bool = False,
    backup_dir: Path | None = None,
    yes: bool = False,
) -> int:
    """Review possible returns and losses using local Markdown notes and trash evidence.

    Pause sync and close editors. Plans prove neither execution nor intent. Review
    one file at a time. Preview by default. No cloud or system trash access.

    Exits 0 on success, 1 on cancellation, 2 on refusal or incomplete input,
    3 if a change stops and 130 on interruption.

    Args:
        vault: Live notes and optional local .trash folder.
        mirror: Separate local mirror, including any numbered copies.
        sync_plans: Local Markdown from Remotely Save's Export Sync Plans.
        drive_trash: Complete local Drive files.list JSON for trashed files.
        quarantine: Exact vault/ or mirror/ path of one reviewed possible return.
        restore: Exact missing vault-relative path to copy from .trash or --download.
        sha256: Full displayed SHA-256 of the selected source.
        download: Local file matching one path-annotated Drive checksum for --restore.
        apply: Move the selected return into originals/ or install the selected restore.
        backup_dir: Empty or missing external folder on the affected filesystem.
            Required with --apply.
        yes: Skip the confirmation prompt for --apply.

    Returns:
        int: The review or action exit code.
    """
    try:
        if apply and backup_dir is None:
            raise ValueError("--apply requires --backup-dir.")
        if download and restore is None:
            raise ValueError("--download requires --restore.")
        for path in (vault, mirror, sync_plans, drive_trash, download, backup_dir):
            if path and path.anchor and not path.is_absolute():
                raise ValueError(f"Choose an unambiguous local path: {path}")
        inputs = trash.Inputs(
            vault.absolute(),
            mirror.absolute(),
            sync_plans.absolute() if sync_plans else None,
            drive_trash.absolute() if drive_trash else None,
            download.absolute() if download else None,
        )
        backup = backup_dir.absolute() if backup_dir else None
        result = trash.review(inputs)
        _print_line("Local evidence only. Plans prove neither execution nor intent.")
        for line in result.lines:
            _print_line(line)
        if quarantine is None and restore is None and sha256 is None and not apply:
            _print_line("Read-only review. Nothing changed.")
            return 0
        action = trash.select(result, quarantine, restore, sha256, backup)
    except (OSError, ValueError, CleanupRefusedError, RecursionError) as error:
        _print_line(f"Refused: {error}")
        return 2
    if action.restore:
        for folder in action.create:
            _print_line(f"Create folder: {folder}")
        _print_line(f"Restore vault/{action.name} from {action.source}")
    else:
        _print_line(f"Quarantine {quarantine} in originals/{action.name}")
    _print_line(f"Source SHA-256 {action.file.sha256}")
    if not apply:
        _print_line("Dry run. Nothing changed. Add --apply and --backup-dir to proceed.")
        return 0
    assert backup is not None
    _print_line(f"Backup folder: {backup}")
    if not yes and not _confirm("Keep sync paused. Apply this one decision?"):
        _print_line("Cancelled. Nothing changed.")
        return 1
    try:
        trash.apply_review(result, action, backup)
    except (OSError, ValueError, CleanupRefusedError, RecursionError, KeyboardInterrupt) as error:
        interrupted = isinstance(error, KeyboardInterrupt)
        _print_line("Interrupted." if interrupted else f"Stopped: {error}")
        _print_line(
            f"Keep sync paused. Check {backup} for manifest.json, files/, originals/ and staged/."
        )
        _print_line("Inspect both paths and compare hashes before manual recovery.")
        return 130 if interrupted else 3
    _print_line(f"Applied one decision. Recovery files: {backup}")
    return 0


@app.command
def merge_folders(
    source: Path,
    /,
    *,
    apply: bool = False,
    backup_dir: Path | None = None,
    yes: bool = False,
) -> int:
    """Merge one numbered folder into its existing plain sibling for local review.

    Pause sync and close editors first. Preview by default. Keep both versions of
    same-name files and review them with check afterwards. Each move is atomic.
    If interrupted, inspect both trees and the backup manifest.json before recovery.
    Cleanup and rollback are manual. The command cannot control cloud or vault sync.

    Exits 0 on success, 1 on cancellation, 2 on refusal, 3 if a merge stops and
    130 on interruption.

    Args:
        source: Exact numbered folder path, such as "D.v1 (1)" beside "D.v1".
        apply: Save verified snapshots of both trees and perform the merge.
        backup_dir: Empty or missing folder outside both trees on the same filesystem.
            Required with --apply.
        yes: Skip the confirmation prompt for --apply.

    Returns:
        int: The preview or merge exit code.
    """
    try:
        if not source.name or source.name == "..":
            raise ValueError("Specify the numbered folder by name.")
        backup = _collapse_parents(backup_dir) if backup_dir else None
        if apply and backup is None:
            raise ValueError("--apply requires --backup-dir.")
        plan = plan_merge(_collapse_parents(source), backup)
    except (OSError, ValueError, CleanupRefusedError) as error:
        _print_line(f"Refused: {error}")
        return 2
    _print_line(f"Source: {plan.source}")
    _print_line(f"Destination: {plan.destination}")
    for folder in plan.create:
        _print_line(f"Create folder: {folder}")
    for old, new in plan.moves.items():
        _print_line(f"Move: {old} -> {new}")
    for folder in plan.remove:
        _print_line(f"Remove empty folder: {folder}")
    _console.print(
        "Existing duplicate copy numbers and nested groups can remain in folders "
        "where no file or subfolder is added directly. Run check after merging."
    )
    if not apply:
        _console.print("Dry run. Nothing changed. Add --apply and --backup-dir to merge.")
        return 0
    assert backup is not None
    _print_line(f"Backup folder: {backup}")
    if not yes and not _confirm("Keep sync paused. Merge these folders?"):
        _console.print("Cancelled. Nothing changed.")
        return 1
    try:
        apply_merge(plan, backup)
    except (OSError, ValueError, CleanupRefusedError, KeyboardInterrupt) as error:
        interrupted = isinstance(error, KeyboardInterrupt)
        reason = "Interrupted" if interrupted else f"Stopped: {error}"
        _print_line(f"{reason}. Keep sync paused. The merge may be partial.")
        _print_line(f"Check {backup} for manifest.json and files/.")
        if isinstance(error, FileExistsError):
            _print_line("Check the folder listing. A short name may refer to another entry.")
        _console.print("Compare both paths and hashes before recovery.")
        return 130 if interrupted else 3
    _print_line(f"Merged. Recovery files: {backup}")
    _print_line(f"Run check on {plan.destination} and review the copies before cleanup.")
    return 0


def _backup_path(path: Path) -> Path:
    """Allow missing backup folders only after the last parent step.

    Args:
        path: The supplied backup folder.

    Returns:
        Path: Absolute folder for the plan and recovery records.

    Raises:
        ValueError: If a component is linked, inaccessible or unsafe to collapse.
    """
    try:
        backup = _collapse_parents(path)
        fileops.check_folders(backup, missing_ok=True)
    except OSError as error:
        raise ValueError(f"Cannot use --backup-dir {path}: {error}") from error
    return backup


def _collapse_parents(path: Path) -> Path:
    """Check through the last .. before shortening a path for use in recovery records."""
    path = path.absolute()
    for parent in (path, *path.parents):
        if parent.name == "..":
            fileops.check_folders(parent)
            return Path(os.path.abspath(path))
    return path


def _print_line(line: str) -> None:
    """Keep each action on one line even with long paths or embedded line breaks."""
    _console.print(Text(line if line.isprintable() else repr(line)), soft_wrap=True)


def _confirm(question: str) -> bool:
    """Ask a yes/no question, counting the end of input as "no".

    Args:
        question: The question, as rich markup.

    Returns:
        bool: True only when the user answers yes; False for no, and when standard input is
            closed or redirected from an empty source.
    """
    try:
        return Confirm.ask(question, console=_console, default=False)
    except EOFError:
        _console.print()  # the prompt is still on its line
        return False


def _check_inputs(
    folder: Path, accept: Path | None, trust_from: Path | None, backup_dir: Path | None = None
) -> dict[str, Review] | None:
    """Validate the independent tree and read any manual acceptances before scanning.

    Args:
        folder: Scanned folder as given, before collapsing any linked ancestors.
        accept: The accept file, or None.
        trust_from: Absolute path of the independent tree, if present.
        backup_dir: User-specified backup path, if present.

    Returns:
        dict[str, Review] | None: Manual reviews or None on refusal.
    """
    if trust_from is not None:
        try:
            check_trust_from(
                folder.absolute(), trust_from, backup_dir.absolute() if backup_dir else None
            )
        except CleanupRefusedError as error:
            _console.print(Text(str(error)))
            return None
    if accept is None:
        return {}
    try:
        if not S_ISDIR(accept.parent.stat().st_mode):
            raise ValueError("the parent is not a folder")
        if not S_ISREG(accept.stat().st_mode):
            raise ValueError("expected a regular file")
        return read_accept_file(accept)
    except (OSError, ValueError) as error:
        _console.print(
            f"[bold red]Cannot use the accept file:[/] --accept {escape(str(accept))}: "
            f"{escape(str(error))}"
        )
        return None


def _check_outputs(
    paths: dict[str, Path | None], accept: Path | None, trust_from: Path | None
) -> list[_ReportOutput] | None:
    """Check all destinations and their aliases before scanning or writing either report.

    Args:
        paths: Output options and paths in write order.
        accept: The input file to protect, if present.
        trust_from: Independent tree to protect, if supplied.

    Returns:
        list[_ReportOutput] | None: Requested reports in write order, or None on any refusal.
    """
    checked: list[_ReportOutput] = []
    seen = [("--accept", accept, True)] if accept is not None else []
    ok = True
    for option, path in paths.items():
        if path is None:
            continue
        try:
            if trust_from is not None:
                _protect_trusted_tree(path.absolute(), trust_from)
            if not S_ISDIR(path.parent.stat().st_mode):
                raise ValueError("its parent is not a folder")
            try:
                existing = path.stat()
            except FileNotFoundError:
                if path.is_symlink() or path.is_junction():
                    raise ValueError("the destination is a broken link") from None
                existing = None
            comparison_path = path
            if existing is None and os.name == "nt" and not path.drive.startswith("\\\\?\\"):
                # resolve() keeps trailing dots and spaces in a missing name. For ordinary
                # Windows paths, abspath() drops them just as file creation will.
                comparison_path = Path(os.path.abspath(path))
            for other_option, other, other_exists in seen:
                if _same_report_path(comparison_path, other) or (
                    existing is not None and other_exists and os.path.samefile(path, other)
                ):
                    raise ValueError(f"names the same file as {other_option}")
            if existing is not None:
                if not S_ISREG(existing.st_mode):
                    raise ValueError("expected a regular file")
                if existing.st_size:
                    _check_previous_report(option, path)
            checked.append(_ReportOutput(option, path, existing, trust_from))
            seen.append((option, comparison_path, existing is not None))
        except (OSError, ValueError, RuntimeError) as error:
            _console.print(
                f"[bold red]Cannot use {option}:[/] {escape(str(path))} {escape(str(error))}"
            )
            ok = False
    return checked if ok else None


def _same_report_path(path: Path, other: Path) -> bool:
    """Compare report names even when one or both files do not exist.

    Args:
        path: First path with the filename that creation will use.
        other: Second path with the same spelling rules applied.

    Returns:
        True if the paths name the same destination. The caller also checks
        existing files for aliases such as hard links.

    Raises:
        OSError: If a parent or filename cannot be compared.
        RuntimeError: If resolving a link loop fails on Python 3.12.
    """
    if sys.platform != "win32":
        return path.resolve() == other.resolve()
    # Ordinary and verbatim paths can reach the same folder under different prefixes.
    if not path.parent.samefile(other.parent):
        return False
    # WindowsPath lowercases both K and the Kelvin sign to k. NTFS distinguishes them.
    compare = ctypes.WinDLL("kernel32", use_last_error=True).CompareStringOrdinal
    compare.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_int,
        ctypes.c_wchar_p,
        ctypes.c_int,
        ctypes.c_int,
    ]
    compare.restype = ctypes.c_int
    ignore_case = 1
    result = int(compare(path.name, -1, other.name, -1, ignore_case))
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result == 2  # CSTR_EQUAL


def _check_previous_report(option: str, path: Path) -> None:
    """Refuse an unrelated file or a flagged report containing a user's review.

    Args:
        option: Report type, either --json or --write-flagged.
        path: Nonempty file that would be replaced.

    Raises:
        ValueError: If the file cannot be recognized as a reusable report.
        OSError: If the file cannot be read.
    """
    content = path.read_bytes().decode("utf-8-sig")
    if option == "--json":
        try:
            report = json.loads(content)
        except (ValueError, RecursionError):
            report = None
        if isinstance(report, dict) and "backup_dir" in report:
            raise ValueError("refusing to overwrite a cleanup manifest")
        if not _is_json_report(report):
            raise ValueError(
                "refusing to overwrite a file that is not a numbered-copies JSON report"
            )
    else:
        header, *lines = content.replace("\r\n", "\n").split("\n")
        if header != FLAGGED_HEADER:
            raise ValueError("refusing to overwrite a file that is not a flagged report")
        if any(line.strip() and not line.lstrip().startswith("#") for line in lines):
            raise ValueError("refusing to overwrite a flagged report with uncommented entries")


def _is_json_report(report: object) -> bool:
    """Recognize the format of a previous `check --json` report before replacement.

    Rule titles and explanations can change between versions. Early reports can
    omit `lone_files`, group `acceptance` and the copy fields `kind` and
    `changed_during_check`. A match cannot establish who wrote the file.
    Replacing the report discards any extra fields.

    Args:
        report: Decoded JSON value after the caller has ruled out cleanup manifests.

    Returns:
        True if the `numbered-copies X.Y.Z` marker, scan metadata, path lists
        and nested rule, result, group and copy records match the report format.
    """
    if not isinstance(report, dict):
        return False
    tool = report.get("tool")
    rules = report.get("rules")
    groups = report.get("groups")
    return (
        isinstance(tool, str)
        and re.fullmatch(r"numbered-copies [0-9]+\.[0-9]+\.[0-9]+", tool) is not None
        and isinstance(report.get("folder"), str)
        and isinstance(report.get("checked_at"), str)
        and report.get("verdict") in _JSON_VERDICTS
        and _is_count(report.get("files_scanned"))
        and isinstance(rules, list)
        and len(rules) > 0
        and all(_is_json_rule(rule) for rule in rules)
        and _is_json_result_list(report.get("folder_results"))
        and _is_path_list(report.get("numbered_dirs"))
        and _is_path_list(report.get("unreadable_dirs"))
        and _is_path_list(report.get("lone_files", []))  # Absent from early reports.
        and isinstance(groups, list)
        and all(_is_json_group(group) for group in groups)
    )


def _is_count(value: object) -> bool:
    """Require a nonnegative integer, excluding JSON booleans."""
    return type(value) is int and value >= 0


def _is_path_list(paths: object) -> bool:
    """Recognize a list of path strings without looking them up."""
    return isinstance(paths, list) and all(isinstance(path, str) for path in paths)


def _is_json_rule(rule: object) -> bool:
    """Check a rule summary, allowing empty counts when no group used the rule."""
    if not isinstance(rule, dict):
        return False
    counts = rule.get("counts")
    return (
        type(rule.get("rule")) is int
        and rule["rule"] > 0
        and isinstance(rule.get("title"), str)
        and isinstance(counts, dict)
        and all(status in _JSON_STATUSES and _is_count(n) for status, n in counts.items())
    )


def _is_json_result_list(results: object) -> bool:
    """Recognize the rule results shared by folders and groups, regardless of wording."""
    return (
        isinstance(results, list)
        and len(results) > 0
        and all(
            isinstance(result, dict)
            and type(result.get("rule")) is int
            and result["rule"] > 0
            and result.get("status") in _JSON_STATUSES
            and isinstance(result.get("detail"), str)
            for result in results
        )
    )


def _is_json_group(group: object) -> bool:
    """Check one group, including each copy and the optional review record."""
    if not isinstance(group, dict):
        return False
    copies = group.get("copies")
    return (
        isinstance(group.get("group"), str)
        and group.get("verdict") in _JSON_VERDICTS
        and isinstance(group.get("accepted"), bool)
        and "kept" in group
        and _is_json_decision(group["kept"], group.get("acceptance"))
        and isinstance(copies, list)
        and len(copies) > 0
        and all(_is_json_copy(copy) for copy in copies)
        and _is_json_result_list(group.get("results"))
    )


def _is_json_decision(kept: object, acceptance: object) -> bool:
    """Check that the kept copy number fits the recorded review method.

    Args:
        kept: Required `kept` value from the group, possibly null.
        acceptance: Review record or None for a null or missing field.

    Returns:
        True for a null number with `keep-all`, or a positive number with no
        record, `accept` or `trust-from`. A `trust-from` record also needs
        string values for `path` and `sha256`.
    """
    if isinstance(acceptance, dict) and acceptance.get("method") == "keep-all":
        return kept is None
    if type(kept) is not int or kept < 1:
        return False
    if acceptance is None:
        return True
    if not isinstance(acceptance, dict):
        return False
    return acceptance.get("method") == "accept" or (
        acceptance.get("method") == "trust-from"
        and isinstance(acceptance.get("path"), str)
        and isinstance(acceptance.get("sha256"), str)
    )


def _is_json_copy(copy: object) -> bool:
    """Recognize a copy record even when the file could not be checked.

    Args:
        copy: One entry from a group's `copies` list, including the plain file.

    Returns:
        True if the required fields are present and all recognized fields have
        compatible types. Failed reads and unchecked copies sharing a number can
        leave null metadata. The `collision` and `target` fields are optional.
    """
    return (
        isinstance(copy, dict)
        and _is_count(copy.get("number"))
        and isinstance(copy.get("name"), str)
        and {"size", "mtime_ns", "sha256", "characters", "error"} <= copy.keys()
        and (copy["size"] is None or _is_count(copy["size"]))
        and (copy["mtime_ns"] is None or type(copy["mtime_ns"]) is int)
        and isinstance(copy["sha256"], str | None)
        and (copy["characters"] is None or _is_count(copy["characters"]))
        and isinstance(copy["error"], str | None)
        and copy.get("kind") in (None, "text", "binary", "empty", "too large")
        and isinstance(copy.get("changed_during_check"), bool | None)
        and isinstance(copy.get("collision", False), bool)
        and isinstance(copy.get("target", ""), str)
    )


def _protect_trusted_tree(path: Path, trust_from: Path) -> None:
    """Keep reports outside the trusted folder, including aliases to existing files.

    Args:
        path: Absolute report destination.
        trust_from: The read-only trusted tree.

    Raises:
        ValueError: If a destination overlaps or could refer to a trusted file.
        OSError: If an ancestor is linked or cannot be checked.
    """
    fileops.check_folders(trust_from)
    fileops.check_folders(path.parent)
    try:
        info = path.lstat()
    except FileNotFoundError:
        pass
    else:
        if not S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("expected an unlinked regular report file with --trust-from")
    fileops.require_separate(path, trust_from)


def _flagged_output(report: FolderReport, path: str) -> tuple[str, str]:
    """Prepare the review file and its summary of omitted entries.

    Args:
        report: The folder report.
        path: Destination escaped for display.

    Returns:
        tuple[str, str]: File contents and the message to print after a successful write.
    """
    flagged = flagged_report(report)
    message = f"{flagged.count} flagged group(s) written to {path}"
    if flagged.rule_9:
        message += f"; {flagged.rule_9} of them cannot be accepted (rule 9)"
    for reason, total in flagged.path_omissions.items():
        message += f"; {total} without an entry ({reason} in path)"
    return flagged.text, message


def _write_report(output: _ReportOutput, text: str, *, errors: str) -> None:
    """Create a report exclusively or update the unchanged file checked before the scan.

    Args:
        output: Destination, pre-scan file information and trusted tree to protect.
        text: Complete contents to write.
        errors: UTF-8 encoding error handler for this format.

    Raises:
        OSError: If opening, writing or truncating the report fails.
        ValueError: If the destination changed or the report cannot be encoded.
    """
    path, previous, trust_from = output.path, output.previous, output.trust_from
    data = text.replace("\n", os.linesep).encode("utf-8", errors=errors)
    if trust_from is not None:
        _protect_trusted_tree(path.absolute(), trust_from)
    if previous is None:
        with path.open("xb") as new_file:
            new_file.write(data)
        return
    with path.open("r+b") as existing:
        current = os.fstat(existing.fileno())
        if (
            not os.path.samestat(previous, current)
            or (trust_from is not None and current.st_nlink != 1)
            or previous.st_size != current.st_size
            or previous.st_mtime_ns != current.st_mtime_ns
        ):
            raise ValueError("the destination changed during the scan")
        existing.write(data)
        existing.truncate()


def _check(
    root: Path,
    exclude_dir: list[str] | None,
    accepted: dict[str, Review],
    trust_from: Path | None,
    *,
    diff: bool = False,
) -> FolderReport | None:
    """Scan `root`, read every copy with a progress bar, and evaluate the rules.

    Display warnings for ignored manual reviews before printing the final results.

    Args:
        root: Absolute folder to check.
        exclude_dir: Folder-name patterns to skip.
        accepted: Manual reviews by relative group path.
        trust_from: Optional independent local tree, separate from the scan.
        diff: Keep checked text for the diff previews.

    Returns:
        FolderReport | None: The report, or None for invalid trust or keep-all inputs.
    """
    result = scan_folder(root, exclude_dirs=exclude_dir or ())
    with Progress(console=_console, transient=True) as progress:
        task = progress.add_task("Reading copies", total=len(result.groups))
        try:
            report = check_folder(
                result,
                accepted=accepted,
                trust_from=trust_from,
                diff=diff,
                on_group=lambda _report: progress.advance(task),
            )
        except fileops.TrustFromError as error:
            _console.print(Text(str(error)))
            return None
        except ValueError as error:
            _console.print(Text(f"Cannot use --accept: {error}"))
            return None
    diagnostics = report.review_diagnostics
    if paths := diagnostics.missing:
        _console.print(
            f"[yellow]{len(paths)} accepted path(s) match no group:[/] "
            + ", ".join(escape(path) for path in paths)
        )
    if paths := diagnostics.unsafe:
        _console.print(
            f"[yellow]{len(paths)} accepted group(s) fail rule 9 and cannot be accepted:[/] "
            + ", ".join(escape(path) for path in paths)
        )
    if paths := diagnostics.unrepresentable:
        _console.print(
            f"[yellow]{len(paths)} group(s) cannot be accepted because their paths contain "
            "a line separator:[/] " + ", ".join(escape(repr(path)) for path in paths)
        )
    if paths := diagnostics.stale:
        _console.print(
            f"[yellow]{len(paths)} group(s) changed since the review. "
            "Ignoring their --accept entries:[/] " + ", ".join(escape(path) for path in paths)
        )
    return report


def _print_scan_summary(result: ScanResult) -> None:
    """Print the scanned folder and its file, group, and copy counts.

    Args:
        result: The scan.
    """
    # Nested groups can share a path. Compare strings since Path ignores case on Windows.
    sizes = {str(copy.path): copy.size for group in result.groups for copy in group.all_copies}
    total = sum(size for size in sizes.values() if size is not None)
    _console.print(f"[bold]Folder:[/] {escape(str(result.root))}")
    _console.print(
        f"{result.files_scanned:,} files scanned, {len(result.groups):,} groups, "
        f"{len(sizes):,} files in groups ({format_size_bytes(total)})"
    )


def _print_scan_lists(result: ScanResult) -> None:
    """Print what a scan found besides its groups, each list only when it has paths.

    Only `merge-folders` merges numbered folders. The groups inside them are warned, so
    `clean` takes them only with ``--include-warned``. The folders that could not be listed
    have files missing from the groups. A lone numbered file has no plain file and no other
    copy, so it is in no group; that list is for information, it never changes the verdict,
    and `clean` never touches those files.

    Args:
        result: The scan.
    """
    _print_path_list(
        "Numbered folders",
        "preview with merge-folders. Cleaning groups inside requires --include-warned",
        result.numbered_dirs,
        result.root,
    )
    _print_path_list(
        "Folders that could not be listed",
        "so their files are missing",
        result.unreadable_dirs,
        result.root,
    )
    _print_path_list(
        "Lone numbered files",
        "no plain file and no other copy; listed for information, never cleaned",
        result.lone_files,
        result.root,
    )


def _print_path_list(title: str, note: str, paths: list[Path], root: Path) -> None:
    """Print a heading and the paths below it, relative to the scanned folder.

    Nothing is printed without paths. A long list ends with the number of paths left out.

    Args:
        title: What the paths are, such as ``"Numbered folders"``.
        note: Why they are listed, shown after the count.
        paths: The folders or files.
        root: The scanned folder.
    """
    if not paths:
        return
    names = sorted(path.relative_to(root).as_posix() for path in paths)
    _console.print(f"[bold]{title} ({len(names)}),[/] {note}:")
    for name in names[:_PATH_LIST_LIMIT]:
        _console.print(f"  {escape(name)}")
    if len(names) > _PATH_LIST_LIMIT:
        _console.print(f"  ... and {len(names) - _PATH_LIST_LIMIT} more")


def _print_report(report: FolderReport, *, diff: bool, include_warned: bool) -> None:
    """Print the rules table, the flagged and warned groups, optional diffs, and the verdict.

    Args:
        report: The folder report.
        diff: Whether to print line differences for warned and flagged text groups.
        include_warned: Whether a cleanup would include warned groups, for the verdict line.
    """
    root = report.scan.root
    _print_scan_summary(report.scan)
    _print_scan_lists(report.scan)

    counts = report.rule_counts()
    folder_details = {r.rule: r.detail for r in report.global_results}
    table = Table(title="Rules", title_justify="left")
    columns: list[tuple[str, JustifyMethod]] = [
        ("", "center"),
        ("#", "right"),
        ("Rule", "left"),
        ("green", "right"),
        ("yellow", "right"),
        ("red", "right"),
        ("n/a", "right"),
        ("Folder", "left"),
    ]
    for name, justify in columns:
        table.add_column(name, justify=justify)
    for rule, title in RULES.items():
        rule_counts = counts[rule]
        worst = max(rule_counts, default=Status.NA)
        table.add_row(
            _MARK[worst],
            str(rule),
            escape(title),
            *(str(rule_counts.get(s, "")) for s in (Status.GREEN, Status.YELLOW, Status.RED)),
            str(rule_counts.get(Status.NA, "")),
            escape(folder_details.get(rule, "")),
        )
    _console.print(table)

    flagged = [g for g in report.groups if g.verdict is Status.RED]
    warned = [g for g in report.groups if g.verdict is Status.YELLOW]
    if flagged:
        _console.print(_group_table(f"Flagged groups ({len(flagged)})", flagged, root))
    if warned:
        _console.print(_group_table(f"Warned groups ({len(warned)})", warned, root))
        for checked in warned:
            if checked.trusted_path is not None:
                name = checked.group.relative_to(root)
                reason = f"kept SHA-256 matches {checked.trusted_path}"
                _console.print(Text(f"Automatically accepted {name}: {reason}"))
    if diff:
        for group_report in flagged + warned:
            _print_diffs(group_report, root)

    separate = [g for g in report.groups if g.keep_all]
    for checked in separate:
        name = checked.group.relative_to(root)
        if needs_include_warned(checked) and not include_warned:
            _console.print(Text(f"keep-all {name} (left alone without --include-warned)"))
            continue
        _console.print(Text(f"keep-all {name}"))
        for copy in checked.group.copies.values():
            source = copy.path.relative_to(root).as_posix()
            target = copy.separate_path.relative_to(root).as_posix()
            if copy.number:
                _console.print(Text(f"  {source} -> {target}"))
            else:
                _console.print(Text(f"  {source} (unchanged)"))

    clear = len(report.groups) - len(flagged) - len(warned)
    counted = f"{len(flagged)} flagged, {len(warned)} warned, {clear} clear"
    if report.scan.unreadable_dirs:
        message = f"incomplete scan (rule 10). Cleanup is blocked. Found {counted}."
    elif report.verdict is Status.GREEN:
        if separate:
            message = f"every rule passed; clean honors {len(separate)} keep-all decision(s)"
        else:
            message = f"every rule passed; clean would keep (max) in all {clear} groups"
    elif report.verdict is Status.YELLOW:
        message = _yellow_message(report, f"{counted} groups", include_warned=include_warned)
    else:
        accept = (
            "accept reviewed groups with --accept, "
            if any(g.has_accept_entry(root) for g in flagged)
            else ""
        )
        message = (
            f"{counted} groups. Review the flagged ones (--diff), {accept}or leave them out with "
            "--skip-flagged"
        )
    _console.print(f"Verdict: {_WORD[report.verdict]}: {message}")


def _yellow_message(report: FolderReport, counted: str, *, include_warned: bool) -> str:
    """Explain a yellow verdict: where the warnings are and what `clean` does about them.

    `--include-warned` is mentioned only for warned groups that a cleanup would otherwise leave
    out (`needs_include_warned`), so not for accepted groups outside numbered folders.

    Args:
        report: The folder report.
        counted: The counts of flagged, warned and clear groups, as the verdict line shows them.
        include_warned: Whether a cleanup would include warned groups.

    Returns:
        str: The text after the verdict word.
    """
    warned = [g for g in report.groups if g.verdict is Status.YELLOW]
    folder_rules = [r.rule for r in report.global_results if r.status is Status.YELLOW]
    rules = f"rule{'s' if len(folder_rules) > 1 else ''} " + " and ".join(map(str, folder_rules))
    acts_on = "clean acts on clear and accepted groups"
    if not warned:
        return f"warnings about the folder only ({rules}); {acts_on}"
    warnings = f"warnings only ({counted})" + (
        f" and about the folder ({rules})" if folder_rules else ""
    )
    if not any(needs_include_warned(g) for g in warned):
        return f"{warnings}; {acts_on}"
    if include_warned:
        return f"{warnings}; {acts_on} and, as asked, on warned ones"
    return f"{warnings}; {acts_on}, plus --include-warned"


def _group_table(title: str, reports: list[GroupReport], root: Path) -> Table:
    """Build a table of groups with their copies and their yellow and red results.

    Args:
        title: Table title.
        reports: Group reports to show.
        root: The scanned folder, for relative paths.

    Returns:
        Table: The table.
    """
    table = Table(title=title, title_justify="left", show_lines=True)
    table.add_column("Group")
    table.add_column("Copies (size, modified, characters)")
    table.add_column("Rules")
    for report in reports:
        group = report.group
        kept_number = None if report.keep_all else group.max_number
        copies = []
        for copy in group.all_copies:
            content = report.content_for(copy)
            count = content.characters if content is not None else None
            chars = f", {count:,} chars" if count is not None else ""
            copies.append(_copy_line(copy, group, kept_number, extra=chars))
        results = [
            f"{_MARK[r.status]} {r.rule}: {escape(r.detail)}"
            for r in report.results
            if r.status >= Status.YELLOW
        ]
        name = escape(group.relative_to(root))
        if report.accepted:
            name += " [dim](keep-all)[/]" if report.keep_all else " [dim](accepted)[/]"
        table.add_row(name, "\n".join(copies), "\n".join(results))
    return table


def _print_diffs(report: GroupReport, root: Path) -> None:
    """Print a unified diff from each other copy to the kept copy, for text groups.

    Rich expands tabs to spaces, so escape tabs and backslashes on changed lines with tabs.
    Put the label before the diff sign so file content cannot imitate it.

    Args:
        report: The group report.
        root: The scanned folder, for the heading.
    """
    group = report.group
    kept_number = group.max_number
    kept_text = report.contents[kept_number].text
    if kept_text is None:
        return
    _console.rule(Text(group.relative_to(root)))
    kept_lines = None
    for number, content in report.contents.items():
        if number == kept_number or content.text is None:
            continue
        if kept_lines is None:
            kept_lines = kept_text.splitlines()
        lines = difflib.unified_diff(
            content.text.splitlines(),
            kept_lines,
            fromfile=copy_label(number),
            tofile=copy_label(kept_number),
            lineterm="",
            n=1,
        )
        showed_tabs = False
        for line in islice(lines, _DIFF_LINES):
            style = {"+": "green", "-": "red", "@": "cyan"}.get(line[:1], "")
            if "\t" in line and line.startswith(("+", "-")):
                display = "[escaped] " + line.replace("\\", r"\\").replace("\t", r"\t")
                showed_tabs = True
            else:
                display = line
            _console.print(Text(display, style=style))
        omitted = sum(1 for _ in lines)
        if omitted:
            _console.print(f"[dim]... {omitted} more diff lines[/]")
        if showed_tabs:
            _console.print(
                Text(r"[escaped] lines use \t for a tab and \\ for a backslash.", style="dim")
            )


def _plan_summary(planned: list[PlannedGroup]) -> str:
    """Describe the same changes in the dry run and the confirmation question."""
    groups = len(planned)
    moves = sum(len(group.move) for group in planned)
    separate = sum(len(p.rename) for p in planned if p.report.keep_all)
    summary = f"For {groups} group{'s' if groups != 1 else ''}, back up every copy in files/"
    if separate:
        files = "file" if separate == 1 else "files"
        summary += f" and rename {separate} numbered {files} in place (keep-all)"
        if not moves:
            return summary
        summary += ". For the other groups"
    return (
        f"{summary}, move {moves} older file{'s' if moves != 1 else ''} to originals/ "
        "and give each kept copy its plain name"
    )


def _print_plan(plan: CleanupPlan) -> None:
    """Print which groups a cleanup would change, and which groups it leaves alone.

    Args:
        plan: Selection and omissions for the scanned folder.
    """
    title = "Partial plan" if plan.incomplete else "Plan"
    warned = len(plan.omitted_warned)
    _console.print(
        f"[bold]{title}:[/] {_plan_summary(plan.selected)}.\n"
        f"Left alone: {len(plan.flagged)} flagged and {warned} warned groups"
        + (" (add --include-warned to clean those)." if warned and not plan.incomplete else ".")
    )
    if not plan.selected:
        return
    table = Table(title_justify="left")
    table.add_column("Group")
    table.add_column("Keep", justify="center")
    table.add_column("Move to originals/")
    for planned in plan.selected:
        group = planned.report.group
        table.add_row(
            escape(group.relative_to(plan.root)),
            "keep-all" if planned.report.keep_all else copy_label(group.max_number),
            ", ".join(copy_label(c.number) for c in planned.move),
        )
    _console.print(table)


def _print_outcomes(outcomes: list[GroupOutcome]) -> None:
    """Print how the cleanup went.

    Args:
        outcomes: One outcome per handled group.
    """
    done = [o for o in outcomes if o.status == "done"]
    others = [o for o in outcomes if o.status != "done"]
    _console.print(f"[bold green]{len(done)} group{'s' if len(done) != 1 else ''} cleaned.[/]")
    if others:
        table = Table(title="Not cleaned", title_justify="left")
        table.add_column("Group")
        table.add_column("Status")
        table.add_column("Why")
        for outcome in others:
            table.add_row(escape(outcome.group), outcome.status, escape(outcome.detail))
        _console.print(table)


def _report_json(report: FolderReport) -> dict[str, object]:
    """Turn a folder report into JSON-ready data.

    Args:
        report: The folder report.

    Returns:
        dict[str, object]: The report with every rule count, group, copy, and hash.
    """
    root = report.scan.root
    counts = report.rule_counts()
    return {
        "tool": f"numbered-copies {__version__}",
        "folder": str(root),
        "checked_at": datetime.now(tz=UTC).astimezone().isoformat(timespec="seconds"),
        "verdict": report.verdict.name.lower(),
        "files_scanned": report.scan.files_scanned,
        "rules": [
            {
                "rule": rule,
                "title": title,
                "counts": {s.name.lower(): n for s, n in sorted(counts[rule].items())},
            }
            for rule, title in RULES.items()
        ],
        "folder_results": [
            {"rule": r.rule, "status": r.status.name.lower(), "detail": r.detail}
            for r in report.global_results
        ],
        "numbered_dirs": [str(p) for p in report.scan.numbered_dirs],
        "unreadable_dirs": [str(p) for p in report.scan.unreadable_dirs],
        "lone_files": [str(p) for p in report.scan.lone_files],
        "groups": [
            {
                "group": g.group.relative_to(root),
                "verdict": g.verdict.name.lower(),
                "accepted": g.accepted,
                "acceptance": g.acceptance,
                "kept": None if g.keep_all else g.group.max_number,
                "copies": [_copy_json(g, copy) for copy in g.group.all_copies],
                "results": [
                    {"rule": r.rule, "status": r.status.name.lower(), "detail": r.detail}
                    for r in g.results
                ],
            }
            for g in report.groups
        ],
    }


def _copy_json(report: GroupReport, copy: CopyFile) -> dict[str, object]:
    """Describe a scanned file without borrowing another file's content for the same slot.

    Args:
        report: The checked group.
        copy: One of the files in the scan, including any extra file sharing a number.

    Returns:
        dict[str, object]: Metadata for every file and content fields only where checked.
    """
    group = report.group
    content = report.content_for(copy)
    data: dict[str, object] = {
        "number": copy.number,
        "name": copy.path.name,
        "size": copy.size,
        "mtime_ns": copy.mtime_ns,
        "sha256": content.sha256 if content else None,
        "kind": content.kind if content else None,
        "characters": content.characters if content else None,
        "error": content.error if content else None,
        "changed_during_check": content.changed_during_check if content else None,
    }
    if copy.number in group.slot_collisions:
        data["collision"] = True
    if report.keep_all:
        data["target"] = copy.separate_path.name
    return data


def _newest_label(group: Group) -> str:
    """Name every copy of a group that has the newest modification time.

    Args:
        group: The group.

    Returns:
        str: The labels in ascending order, such as ``"(2)"`` or ``"plain, (2)"``, or ``"?"``
            when no copy could be stat'ed.
    """
    times = [copy.mtime_ns for copy in group.all_copies if copy.mtime_ns is not None]
    if not times:
        return "?"
    newest = max(times)
    return ", ".join(
        escape(copy.path.name) if copy.number in group.slot_collisions else copy_label(copy.number)
        for copy in group.all_copies
        if copy.mtime_ns == newest
    )


def _copy_line(copy: CopyFile, group: Group, kept_number: int | None, *, extra: str = "") -> str:
    """Describe one copy on one line: label, size, modification time, and extras.

    Args:
        copy: The copy.
        group: The group, to distinguish a shared number from a unique kept copy.
        kept_number: The highest copy number, or None to mark every copy in a keep-all group.
        extra: Text appended after the time, such as a character count.

    Returns:
        str: Rich markup for the line.
    """
    # Exact bytes: copies often differ by a few bytes, which rounded units would hide.
    size = f"{copy.size:,} B" if copy.size is not None else "?"
    when = format_time(copy.mtime_ns) if copy.mtime_ns is not None else "?"
    line = f"{copy_label(copy.number)} {size}, {when}{extra}"
    if copy.number in group.slot_collisions:
        return f"{line}  {escape(copy.path.name)} (shared number)"
    if kept_number is None or copy.number == kept_number:
        return f"[bold]{line}  <- kept[/]"
    return line


def main() -> None:
    """Run the command line and exit with the command's exit code."""
    # Windows consoles and pipes may default to a legacy code page without "●" or non-ASCII
    # file names.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace")
    app(result_action="sys_exit")
