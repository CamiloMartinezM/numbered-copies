"""The ten rules that decide whether a group's highest-numbered copy is clearly the one to keep.

Rules 2 to 9 judge one group and rules 1 and 10 judge the whole folder; rule 10 also gives a
group inside a numbered folder a result of its own. Each result is green (fine), yellow (a
warning), red (do not proceed), or n/a (the rule does not apply, such as a character count for
a PDF). A group is *clear* with no yellow or red, *warned* with yellow but no red, and
*flagged* with any red.
"""

from __future__ import annotations

import enum
import hashlib
import itertools
import os
import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from stat import S_ISREG
from typing import TYPE_CHECKING

from numbered_copies import fileops
from numbered_copies.copies import (
    CopyFile,
    FileContent,
    Group,
    ScanResult,
    group_key,
    is_numbered_folder_name,
    read_content,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

__all__ = [
    "ACCEPTABLE_RULES",
    "FLAGGED_HEADER",
    "RULES",
    "FlaggedReport",
    "FolderReport",
    "GroupReport",
    "Review",
    "ReviewDiagnostics",
    "RuleResult",
    "Status",
    "check_folder",
    "copy_label",
    "evaluate_group",
    "fingerprint",
    "flagged_report",
    "format_time",
    "read_accept_file",
    "review_path_problem",
    "trusted_match",
]

RULES: dict[int, str] = {
    1: "Every group has the same highest copy number",
    2: "Complete ladder: plain file and copies (1) to (max), no gaps, all spelled alike",
    3: "(max) is the largest copy in bytes",
    4: "(max) has at least as many characters as the plain file",
    5: "(max) has at least as many characters as every other copy",
    6: "(max) is the newest copy",
    7: "The newest copy is the largest",
    8: "No missing lines or differing binary or oversized content",
    9: "Safe to act on: every copy readable and unchanged during the check, (max) not empty, "
    "no nested copies, one file per copy number",
    10: "Every folder was listed and none is a numbered copy",
}

# Rules whose red result turns yellow once the user has reviewed and accepted the group.
ACCEPTABLE_RULES = frozenset({2, 3, 4, 5, 6, 7})

# Independent bytes can settle only disagreements about content.
_CONTENT_RULES = {3, 4, 5, 7, 8}

FLAGGED_HEADER = "# Groups flagged red by `numbered-copies check` in:"

# An accept-file entry: the reviewed group's fingerprint, exactly two spaces, and its relative
# path to the end of the line, with any spaces it starts or ends with. Whitespace before the
# fingerprint is ignored, and the path needs at least one character that is not whitespace.
_ACCEPT_ENTRY = re.compile(
    r"^\s*(?P<keep_all>keep-all )?(?P<fingerprint>[0-9a-f]{16}) {2}(?P<path>.*\S.*)$"
)

# The characters `str.splitlines()` ends a line at. The accept file's lines end only at a line
# feed, but an editor or another program may split at these too, so `flagged_report` never writes
# one: in a comment it shows an escape such as ``\u2028`` instead, and a group whose path holds
# one gets no entry.
_LINE_END_CHARS = re.compile("[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]")

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class Status(enum.IntEnum):
    """Outcome of one rule. Higher is worse; n/a sorts below green so it never raises a verdict."""

    NA = -1
    GREEN = 0
    YELLOW = 1
    RED = 2


@dataclass(frozen=True)
class RuleResult:
    """One rule's outcome for a group or for the folder.

    Attributes:
        rule: Rule number, a key of `RULES`.
        status: The outcome.
        detail: A short explanation with the numbers behind the outcome.
    """

    rule: int
    status: Status
    detail: str


@dataclass(frozen=True)
class Review:
    """The copies a person reviewed and whether to keep them all separately."""

    fingerprint: str
    keep_all: bool = False


@dataclass(frozen=True)
class ReviewDiagnostics:
    """Paths of ignored manual reviews, before considering independent evidence.

    The paths are sorted except for unrepresentable ones, which follow review file order.
    """

    missing: list[str]
    unsafe: list[str]
    unrepresentable: list[str]
    stale: list[str]


@dataclass(frozen=True)
class GroupReport:
    """The rules evaluated for one group.

    Attributes:
        group: The group.
        contents: What reading each copy gave, keyed by copy number. Folder checks retain
            decoded text only for requested diffs.
        results: Results of rules 2 to 9, in rule order, then rule 10 when the group lies inside
            a numbered folder below the scanned folder.
        accepted: Whether a manual review or independent match accepted this group.
        trusted_path: The independent plain file used for automatic acceptance, if any.
        keep_all: Keep the plain file in place and give each numbered file a separate name.
    """

    group: Group
    contents: dict[int, FileContent]
    results: list[RuleResult]
    accepted: bool
    trusted_path: Path | None = None
    keep_all: bool = False

    @property
    def acceptance(self) -> dict[str, str] | None:
        """Return the same acceptance record for the JSON report and the cleanup plan."""
        if self.keep_all:
            return {"method": "keep-all"}
        if self.trusted_path is None:
            return {"method": "accept"} if self.accepted else None
        digest = self.contents[self.group.max_number].sha256
        assert digest is not None
        return {"method": "trust-from", "path": str(self.trusted_path), "sha256": digest}

    @property
    def verdict(self) -> Status:
        """Worst status among the results: green (clear), yellow (warned), or red (flagged)."""
        return max([Status.GREEN, *(r.status for r in self.results)])

    @property
    def acceptable(self) -> bool:
        """Whether a review could accept this group: False when it fails rule 9."""
        return not _fails_rule_9(self.results)

    def content_for(self, copy: CopyFile) -> FileContent | None:
        """Return checked contents only for the file compared at this copy number."""
        if copy.path.name == self.group.copies[copy.number].path.name:
            return self.contents[copy.number]
        return None

    def has_accept_entry(self, root: Path) -> bool:
        """Whether the group can have an entry in the review file relative to this root."""
        return _entry_problem(self, self.group.relative_to(root)) is None


@dataclass(frozen=True)
class FlaggedReport:
    """A review file and the counts for its summary.

    Attributes:
        text: Commented entries and explanations in scan order.
        count: All flagged groups, including those without an entry.
        rule_9: Groups omitted because they fail rule 9.
        path_omissions: Remaining omissions by path problem, in order of first occurrence.
    """

    text: str
    count: int
    rule_9: int
    path_omissions: dict[str, int]


@dataclass(frozen=True)
class FolderReport:
    """The rules evaluated for a whole scan.

    Attributes:
        scan: The scan the report is based on.
        groups: One report per group, in scan order.
        global_results: Results of rules 1 and 10.
        review_diagnostics: Manual reviews that could not be applied.
        trust_from: Independent tree to protect, even when no evidence matched.
    """

    scan: ScanResult
    groups: list[GroupReport]
    global_results: list[RuleResult]
    review_diagnostics: ReviewDiagnostics
    trust_from: Path | None = None

    @property
    def verdict(self) -> Status:
        """Worst status over the folder rules and every group's verdict."""
        statuses = [r.status for r in self.global_results] + [g.verdict for g in self.groups]
        return max([Status.GREEN, *statuses])

    def rule_counts(self) -> dict[int, dict[Status, int]]:
        """Count each rule's statuses over the folder (rules 1 and 10) or the groups.

        Rule 10 counts the folder's own result plus one result for each group inside a
        numbered folder.

        Returns:
            dict[int, dict[Status, int]]: For every rule number, the statuses that occurred
                and how often.
        """
        counts: dict[int, Counter[Status]] = {rule: Counter() for rule in RULES}
        for result in self.global_results:
            counts[result.rule][result.status] += 1
        for group in self.groups:
            for result in group.results:
                counts[result.rule][result.status] += 1
        return {rule: dict(counter) for rule, counter in counts.items()}


def evaluate_group(
    group: Group,
    contents: dict[int, FileContent],
    *,
    root: Path | None = None,
    accepted: bool = False,
) -> GroupReport:
    """Evaluate rules 2 to 9 and, when given a root, the group's part of rule 10.

    When a copy cannot be stat'ed or read, or changed during the check, rule 9 is red and rules
    3 to 8 are n/a, because their comparisons would rest on missing or mixed data.
    For a group already checked by `check_folder`, use its saved `GroupReport.results`.

    Args:
        group: The group to judge.
        contents: Results of `read_content` keyed by copy number, including decoded text.
        root: Check for numbered folders between this root (excluded) and the group.
        accepted: Whether the user reviewed and accepted the group; its red results for rules
            2 to 7 then count as yellow. Ignored for a group that fails rule 9, which cannot
            be accepted.

    Returns:
        GroupReport: The results in rule order.

    Raises:
        ValueError: If rules 4, 5 or 8 need text that has been released or the group lies
            outside the supplied root.
    """
    kept = group.max_number
    unreadable = [
        number
        for number, copy in group.copies.items()
        if copy.size is None or copy.mtime_ns is None or contents[number].error is not None
    ]
    changed = [number for number in group.copies if contents[number].changed_during_check]

    results = [_ladder_rule(group)]
    if unreadable or changed:
        reasons = []
        if unreadable:
            reasons.append(", ".join(copy_label(n) for n in unreadable) + " could not be read")
        if changed:
            reasons.append(_changed_during_check(changed))
        reason = "not evaluated: " + "; ".join(reasons)
        results += [RuleResult(rule, Status.NA, reason) for rule in (3, 4, 5, 6, 7, 8)]
    else:
        sizes = {n: c.size for n, c in group.copies.items() if c.size is not None}
        mtimes = {n: c.mtime_ns for n, c in group.copies.items() if c.mtime_ns is not None}
        hashes = {n: contents[n].sha256 for n in group.copies}
        results += [
            _size_rule(kept, sizes),
            _plain_chars_rule(kept, contents),
            _all_chars_rule(kept, contents),
            _newest_rule(kept, mtimes, hashes),
            _newest_largest_rule(mtimes, sizes, hashes),
            _content_rule(kept, contents),
        ]
    results.append(_safety_rule(group, unreadable, changed))

    accepted = accepted and not _fails_rule_9(results)
    if accepted:
        results = [
            RuleResult(r.rule, Status.YELLOW, f"accepted after review: {r.detail}")
            if r.status is Status.RED and r.rule in ACCEPTABLE_RULES
            else r
            for r in results
        ]
    if root is not None:
        in_numbered_folder = _numbered_folder_rule(group, root)
        if in_numbered_folder is not None:
            results.append(in_numbered_folder)
    return GroupReport(group, contents, results, accepted)


def check_folder(
    scan: ScanResult,
    *,
    accepted: Mapping[str, Review] | None = None,
    trust_from: Path | None = None,
    diff: bool = False,
    on_group: Callable[[GroupReport], None] | None = None,
) -> FolderReport:
    """Read every copy of every group and evaluate all ten rules.

    A group inside a numbered folder below the scanned folder also gets a yellow rule 10
    result naming that folder, so it counts as warned.

    Args:
        scan: The scan to judge.
        accepted: Reviews by relative group path. An acceptance applies only while the
            group's copies still have the reviewed fingerprint.
        trust_from: Independent local folder of intended versions. Matching evidence can
            settle content disagreements only after all keep-all requests are honored.
        diff: Keep checked text for diffs of warned and flagged groups.
        on_group: Called for progress after reading each group, before independent evidence.

    Returns:
        FolderReport: Final groups in scan order, folder rules 1 and 10, and ignored reviews.

    Raises:
        fileops.TrustFromError: If the roots overlap or either path passes through a link
            or cannot be checked, even when the scan has no groups.
        ValueError: If any keep-all request cannot be honored, even for a now clear group.
    """
    if trust_from is not None:
        trust_from = fileops.check_trusted_tree(scan.root, trust_from)
    accepted = accepted or {}
    pending = dict(accepted)
    unsafe = []
    unrepresentable = set()
    stale = []
    reports = []
    for group in scan.groups:
        relative = group.relative_to(scan.root)
        review = pending.pop(relative, None)
        contents = {
            number: read_content(
                copy.path,
                scanned_size=copy.size,
                scanned_mtime_ns=copy.mtime_ns,
            )
            for number, copy in group.copies.items()
        }
        problem = review_path_problem(relative) if review is not None else None
        reviewed = (
            review is not None and problem is None and review.fingerprint == fingerprint(contents)
        )
        report = evaluate_group(group, contents, root=scan.root, accepted=reviewed)
        if review is not None:
            if not report.acceptable:
                if review.keep_all:
                    raise ValueError(f"keep-all {relative!r} fails rule 9")
                unsafe.append(relative)
            elif problem is not None:
                if review.keep_all:
                    raise ValueError(f"keep-all {relative!r} contains a {problem}")
                unrepresentable.add(relative)
            elif review.keep_all and any(
                _LINE_END_CHARS.search(c.path.name) for c in group.all_copies
            ):
                raise ValueError(f"keep-all {relative!r} contains a line separator")
            elif not report.accepted:
                if review.keep_all:
                    raise ValueError(f"keep-all {relative!r} changed since the review")
                stale.append(relative)
            elif review.keep_all:
                report = replace(report, keep_all=True)
        # A later trusted match leaves the group at least yellow.
        if not diff or report.verdict is Status.GREEN or contents[group.max_number].text is None:
            contents = {
                n: replace(c, text=None) if c.text is not None else c for n, c in contents.items()
            }
            report = replace(report, contents=contents)
        reports.append(report)
        if on_group is not None:
            on_group(report)

    missing_keep_all = sorted(path for path, review in pending.items() if review.keep_all)
    if missing_keep_all:
        raise ValueError(f"keep-all paths match no group: {missing_keep_all!r}")
    diagnostics = ReviewDiagnostics(
        missing=sorted(pending),
        unsafe=sorted(unsafe),
        unrepresentable=[path for path in accepted if path in unrepresentable],
        stale=sorted(stale),
    )
    if trust_from is not None:
        reports = [_accept_trusted(report, scan.root, trust_from) for report in reports]
    return FolderReport(
        scan, reports, [_same_max_rule(scan), _folders_rule(scan)], diagnostics, trust_from
    )


def trusted_match(trust_from: Path, path: Path, report: GroupReport) -> bool:
    """Verify an independent regular file at the group's plain path.

    Args:
        trust_from: Independent folder of intended versions.
        path: The proposed evidence file.
        report: The group and its original hashes.

    Returns:
        bool: False on any uncertainty about the file, its identity or its bytes.
    """
    try:
        fileops.check_folders(path.parent)
        fileops.check_folders(report.group.folder)
        # A case-insensitive lookup or a Windows short name can open a different spelling.
        folder = trust_from
        for part in path.relative_to(trust_from).parts:
            key = group_key(part)
            spellings = [name for name in os.listdir(folder) if group_key(name) == key]
            if spellings != [part]:
                return False
            folder /= part
        with fileops.open_regular_file(path) as source:
            before = os.fstat(source.fileno())
            if before.st_nlink != 1 or before.st_size != report.group.kept.size:
                return False
            for copy in report.group.copies.values():
                info = copy.path.lstat()
                if not S_ISREG(info.st_mode) or os.path.samestat(info, before):
                    return False
            digest = fileops.hash_stream(source)
            after = os.fstat(source.fileno())
        fileops.check_folders(path.parent)
        current = path.lstat()
    except OSError:
        return False
    return (
        digest == report.contents[report.group.max_number].sha256
        and os.path.samestat(before, current)
        and all(
            info.st_nlink == 1
            and info.st_size == before.st_size
            and info.st_mtime_ns == before.st_mtime_ns
            for info in (after, current)
        )
    )


def fingerprint(contents: Mapping[int, FileContent]) -> str:
    """Identify a group's exact state: which copy numbers exist and what each one holds.

    Args:
        contents: What reading each copy gave, keyed by copy number.

    Returns:
        str: 16 hex digits of a SHA-256 over every copy number and its content hash.
    """
    state = "".join(f"{number}:{contents[number].sha256}\n" for number in sorted(contents))
    return hashlib.sha256(state.encode("utf-8")).hexdigest()[:16]


def review_path_problem(relative: str) -> str | None:
    """Name the first reason a slash-separated group path cannot have a review entry."""
    if _LINE_END_CHARS.search(relative):
        return "line separator"
    # Group.relative_to uses / even on Windows, so any backslash here is literal.
    if "\\" in relative:
        return "backslash"
    return None


def read_accept_file(path: Path) -> dict[str, Review]:
    """Read requested acceptances, preserving exact paths for validation by `check_folder`.

    Each entry is optional 'keep-all ', the fingerprint, two spaces, and the path relative to the
    scanned folder, as `flagged_report` writes it. Only Windows accepts backslashes as separators.
    The path otherwise stays exactly as written, including spaces at either end.
    Whitespace before the fingerprint, blank lines, and lines starting with ``#`` (after
    optional whitespace) are ignored.

    A line ends only at a line feed, and a carriage return right before it is dropped, so a file
    saved with Windows line ends reads the same. Any other character that `str.splitlines()`
    would end a line at, such as U+2028, belongs to its line, so a comment cannot end early.

    Args:
        path: The accept file.

    Returns:
        dict[str, Review]: The decision and reviewed fingerprint for each relative path.

    Raises:
        ValueError: For a duplicate path, malformed entry or file that is not UTF-8.
        OSError: If the file cannot be opened or read.
    """
    entries = {}
    content = path.read_bytes().decode("utf-8-sig")
    lines = content.replace("\r\n", "\n").split("\n")
    for number, line in enumerate(lines, start=1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        match = _ACCEPT_ENTRY.match(line)
        if match is None:
            raise ValueError(
                f"{path}, line {number}: expected '<fingerprint>  <path>' with optional "
                f"'keep-all ' prefix, got {line!r}"
            )
        relative = match["path"].replace(os.sep, "/")
        if "\\" in relative:
            raise ValueError(
                f"{path}, line {number}: backslash in {match['keep_all'] or ''}path {relative!r}. "
                "Generate a fresh review with check --write-flagged and use / as the directory "
                "separator. Names with literal backslashes cannot be accepted through this file."
            )
        if relative in entries:
            raise ValueError(
                f"{path}, line {number}: duplicate decision for {relative!r}. "
                "Choose one entry, with or without keep-all."
            )
        entries[relative] = Review(match["fingerprint"], keep_all=bool(match["keep_all"]))
    return entries


def flagged_report(report: FolderReport) -> FlaggedReport:
    r"""Format every flagged group as a commented-out accept entry, after a comment saying why.

    Accepting is opt-in: the user removes the ``# `` in front of the entries of the groups
    they reviewed. Each entry carries the group's fingerprint, so an acceptance lapses if the
    group changes afterwards. A group that fails rule 9 cannot be accepted, so it is written
    as comments only, with its reasons and a note, and has no entry. A literal backslash in
    the relative path also prevents an entry because it could be read as a separator.

    Nothing written ends a line except the line feed that does. A character that
    `str.splitlines()` would end a line at, such as U+2028, can occur in a path or in a reason
    that quotes a file name, and could start a line that reads as an entry nobody uncommented.
    In comments such a character is replaced with a visible escape (``\u2028``), and a group
    whose path holds one has no entry either, because an entry could not name it exactly; it is
    written as comments only, with a note, like a group that fails rule 9.

    Args:
        report: The folder report.

    Returns:
        FlaggedReport: Report text, flagged group count and mutually exclusive omission counts.
    """
    lines = [
        FLAGGED_HEADER,
        f"# {_escape_line_ends(str(report.scan.root))}",
        "# Every entry starts commented out. Review the files, then use clean --accept FILE.",
        '# Remove "# " to keep only (max). A changed group loses this acceptance.',
        "# Groups without a plain file may be distinct documents.",
        '# To keep every file, replace "# " with "keep-all " so the entry reads',
        "# keep-all <fingerprint>  <relative path>",
        "# Leave the plain file in place and rename each copy, e.g. note (2).md to note - 2.md.",
        "# Use one decision per group. An invalid keep-all entry blocks cleanup. Pause sync.",
        "# Rule 9 (unreadable, changed, empty, or nested copies, or two files for one copy",
        "# number) cannot be accepted. These groups have no entry to uncomment.",
        "# A group with a line separator in its relative path also has no entry.",
        "# Use / as the directory separator. Windows also accepts backslashes.",
        "# On Linux and macOS, a literal backslash in a relative path prevents an entry.",
        "",
    ]
    count = 0
    rule_9 = 0
    path_omissions: Counter[str] = Counter()
    for group in report.groups:
        if group.verdict is not Status.RED:
            continue
        count += 1
        reasons = [f"rule {r.rule}: {r.detail}" for r in group.results if r.status is Status.RED]
        lines.append("# " + _escape_line_ends("; ".join(reasons)))
        relative = group.group.relative_to(report.scan.root)
        shown = _escape_line_ends(relative)
        problem = _entry_problem(group, relative)
        if problem == "rule 9":
            rule_9 += 1
            lines.append(f"# cannot be accepted (rule 9), so it has no entry: {shown}")
        elif problem is not None:
            path_omissions[problem] += 1
            reason = (
                "a character that ends a line, shown escaped"
                if problem == "line separator"
                else "a literal backslash"
            )
            lines.append(
                f"# cannot be accepted through this file (its path holds {reason}), "
                f"so it has no entry: {shown}"
            )
        else:
            lines.append(f"# {fingerprint(group.contents)}  {relative}")
    return FlaggedReport("\n".join(lines) + "\n", count, rule_9, dict(path_omissions))


def copy_label(number: int) -> str:
    """Name a copy in messages: ``plain`` for number 0, ``(N)`` otherwise."""
    return "plain" if number == 0 else f"({number})"


def format_time(mtime_ns: int) -> str:
    """Format a modification time in local time, to the second, for any representable time.

    Windows cannot convert times before 1970 to local time, so those are shown in UTC.

    Args:
        mtime_ns: Modification time in nanoseconds since 1970 (negative before 1970).

    Returns:
        str: For example ``"2026-11-03 15:24:45"``, or with a ``" UTC"`` suffix.
    """
    try:
        moment = _EPOCH + timedelta(microseconds=mtime_ns // 1000)
    except OverflowError:
        return f"{mtime_ns} ns since 1970"
    try:
        return moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return moment.strftime("%Y-%m-%d %H:%M:%S UTC")


def _entry_problem(group: GroupReport, relative: str) -> str | None:
    """Give rule 9 priority over path problems when deciding whether to offer an entry."""
    if not group.acceptable:
        return "rule 9"
    return review_path_problem(relative)


def _accept_trusted(report: GroupReport, root: Path, trust_from: Path) -> GroupReport:
    """Accept remaining content disagreements backed by an independent copy of the kept bytes.

    Args:
        report: Results after manual review.
        root: Scanned root.
        trust_from: Independent folder of intended versions.

    Returns:
        GroupReport: The original report or a trusted match with red content results yellow.
    """
    relative = report.group.relative_to(root)
    if not _eligible_for_trust(report, relative):
        return report
    path = trust_from / relative
    if not trusted_match(trust_from, path, report):
        return report
    results = [
        replace(r, status=Status.YELLOW)
        if r.rule in _CONTENT_RULES and r.status is Status.RED
        else r
        for r in report.results
    ]
    return replace(report, results=results, accepted=True, trusted_path=path)


def _eligible_for_trust(report: GroupReport, relative: str) -> bool:
    """Require a complete, safe ladder with one strictly newest copy and a content concern.

    Args:
        report: Results after any manual review.
        relative: Group path relative to the scanned root.

    Returns:
        bool: Whether independent bytes could settle the group's remaining concerns.
    """
    # Independent evidence uses the exact file name, even for a literal backslash.
    if report.accepted or _LINE_END_CHARS.search(relative):
        return False
    status = {r.rule: r.status for r in report.results}
    if any(status[n] is not Status.GREEN for n in (2, 6, 9)):
        return False
    if not any(status[n] >= Status.YELLOW for n in _CONTENT_RULES):
        return False
    # Rule 6 allows equal timestamps for identical bytes. Require strict ordering here.
    kept = report.group.kept
    return all(
        c.mtime_ns is not None and kept.mtime_ns is not None and c.mtime_ns < kept.mtime_ns
        for c in report.group.copies.values()
        if c != kept
    )


def _escape_line_ends(text: str) -> str:
    r"""Replace every character that ends a line with its visible escape.

    Args:
        text: Text for a comment of the flagged file, such as a path.

    Returns:
        str: `text` with each such character shown as ``\n``, ``\x85``, ``\u2028`` and so on;
            `text` itself when it holds none.
    """
    return _LINE_END_CHARS.sub(lambda match: match[0].encode("unicode_escape").decode(), text)


def _ladder_rule(group: Group) -> RuleResult:
    """Rule 2: the plain file and every copy from 1 to the highest exist.

    Missing numbers are counted rather than listed, so a name like ``Scan (20261130).pdf``
    gives a short message. The files must also spell the plain name alike (``a.md`` and
    ``A (2).md`` do not), because a cleanup renames the kept copy to the plain name and so
    changes how it is spelled.

    Args:
        group: The group.

    Returns:
        RuleResult: Red when the plain file or a copy number is missing, or when the files
            spell the plain name differently.
    """
    missing = group.max_number + 1 - len(group.copies)
    problems = []
    if 0 not in group.copies:
        problems.append("no plain file")
        missing -= 1
    if missing:
        shown = min(missing, 3)
        gaps = itertools.islice((n for n in itertools.count(1) if n not in group.copies), shown)
        listed = ", ".join(copy_label(n) for n in gaps)
        more = f" and {missing - shown:,} more" if missing > shown else ""
        problems.append(f"missing {listed}{more}")
    if len(group.spelling_files) > 1:
        problems.append("spellings differ: " + ", ".join(group.spelling_files))
    if problems:
        return RuleResult(2, Status.RED, "; ".join(problems))
    return RuleResult(2, Status.GREEN, f"plain file and copies (1) to ({group.max_number})")


def _size_rule(kept: int, sizes: dict[int, int]) -> RuleResult:
    """Rule 3: the kept copy is at least as large as every other copy.

    Args:
        kept: The kept copy's number.
        sizes: Size in bytes per copy number.

    Returns:
        RuleResult: Red when another copy is larger.
    """
    largest = max(sizes, key=lambda n: (sizes[n], n))
    if sizes[largest] > sizes[kept]:
        return RuleResult(
            3,
            Status.RED,
            f"({kept}) has {sizes[kept]:,} B; {copy_label(largest)} has {sizes[largest]:,} B",
        )
    return RuleResult(3, Status.GREEN, f"({kept}) has {sizes[kept]:,} B, the most")


def _plain_chars_rule(kept: int, contents: dict[int, FileContent]) -> RuleResult:
    """Rule 4: the kept copy has at least as many characters as the plain file.

    Only copies of kind text are compared, and a change between the kinds text and binary, in
    either direction, is red. An empty copy or one too large to compare is neither, so the rule
    leaves it out and it never makes this rule red.

    Args:
        kept: The kept copy's number.
        contents: What reading each copy gave, keyed by copy number.

    Returns:
        RuleResult: Red when the plain file has more characters, or when the plain file and
            the kept copy differ in kind; n/a without a plain file or when there is no text to
            compare, and then naming the copies that were empty or too large.
    """
    if 0 not in contents:
        return RuleResult(4, Status.NA, "no plain file")
    texts = _texts(contents)
    kept_text, plain_text = texts.get(kept), texts.get(0)
    if contents[kept].kind == "binary" and plain_text is not None:
        return RuleResult(4, Status.RED, f"plain is UTF-8 text but ({kept}) is not")
    if contents[0].kind == "binary" and kept_text is not None:
        return RuleResult(4, Status.RED, f"plain is not UTF-8 text but ({kept}) is")
    if kept_text is None or plain_text is None:
        return RuleResult(4, Status.NA, _no_text({0: contents[0], kept: contents[kept]}))
    status = Status.RED if len(kept_text) < len(plain_text) else Status.GREEN
    detail = f"({kept}) has {len(kept_text):,} characters; plain has {len(plain_text):,}"
    return RuleResult(4, status, detail)


def _all_chars_rule(kept: int, contents: dict[int, FileContent]) -> RuleResult:
    """Rule 5: the kept copy has at least as many characters as every other copy.

    Only copies of kind text are compared, and a change between the kinds text and binary, in
    either direction, is red. Empty copies and copies too large to compare are neither, so the
    rule leaves them out and they never make this rule red.

    Args:
        kept: The kept copy's number.
        contents: What reading each copy gave, keyed by copy number.

    Returns:
        RuleResult: Red when another text copy has more characters, or when another copy
            differs in kind from the kept copy (naming those copies); n/a when no text copies
            can be compared, and then naming the copies that were empty or too large. Names
            the copies that were too large to compare.
    """
    texts = _texts(contents)
    kept_text = texts.get(kept)
    others = {n: len(t) for n, t in texts.items() if n != kept}
    skipped = _too_large(contents)
    if contents[kept].kind == "binary" and others:
        labels = ", ".join(copy_label(n) for n in others)
        detail = f"{labels} UTF-8 text but ({kept}) is not"
        return RuleResult(5, Status.RED, _with_note(detail, skipped))
    binary_copies = [n for n, c in contents.items() if c.kind == "binary"]
    if kept_text is not None and binary_copies:
        labels = ", ".join(copy_label(n) for n in binary_copies)
        detail = f"{labels} not UTF-8 text but ({kept}) is"
        return RuleResult(5, Status.RED, _with_note(detail, skipped))
    if kept_text is None or not others:
        return RuleResult(5, Status.NA, _no_text(contents))
    most = max(others, key=lambda n: (others[n], n))
    if others[most] > len(kept_text):
        return RuleResult(
            5,
            Status.RED,
            _with_note(
                f"({kept}) has {len(kept_text):,} characters; "
                f"{copy_label(most)} has {others[most]:,}",
                skipped,
            ),
        )
    return RuleResult(
        5,
        Status.GREEN,
        _with_note(f"({kept}) has {len(kept_text):,} characters, the most", skipped),
    )


def _newest_rule(kept: int, mtimes: dict[int, int], hashes: dict[int, str | None]) -> RuleResult:
    """Rule 6: the kept copy is the newest.

    Args:
        kept: The kept copy's number.
        mtimes: Modification time in nanoseconds per copy number.
        hashes: SHA-256 per copy number.

    Returns:
        RuleResult: Red when another copy is newer; yellow when another copy with different
            content has exactly the same time.
    """
    newer = [n for n in mtimes if mtimes[n] > mtimes[kept]]
    if newer:
        newest = max(newer, key=lambda n: (mtimes[n], n))
        newest_time = format_time(mtimes[newest])
        kept_time = format_time(mtimes[kept])
        if newest_time == kept_time:
            difference_ns = mtimes[newest] - mtimes[kept]
            detail = f"{copy_label(newest)} is newer than ({kept}) by {difference_ns:,} ns"
        else:
            detail = f"{copy_label(newest)} is newer ({newest_time}) than ({kept}) ({kept_time})"
        return RuleResult(6, Status.RED, detail)
    ties = [n for n in mtimes if n != kept and mtimes[n] == mtimes[kept]]
    differing = [n for n in ties if hashes[n] != hashes[kept]]
    if differing:
        labels = ", ".join(copy_label(n) for n in differing)
        return RuleResult(
            6, Status.YELLOW, f"({kept}) shares its time with {labels}, whose content differs"
        )
    return RuleResult(6, Status.GREEN, f"({kept}) is the newest ({format_time(mtimes[kept])})")


def _newest_largest_rule(
    mtimes: dict[int, int], sizes: dict[int, int], hashes: dict[int, str | None]
) -> RuleResult:
    """Rule 7: whichever copy is newest is also the largest.

    Args:
        mtimes: Modification time in nanoseconds per copy number.
        sizes: Size in bytes per copy number.
        hashes: SHA-256 per copy number.

    Returns:
        RuleResult: Red when the newest copy is smaller than another. When copies with
            different content share the newest time, red if every one of them is smaller than
            the largest copy (whichever is chosen, the newest version is smaller), yellow if
            one is as large as the largest copy, so the tie decides the outcome.
    """
    newest_time = max(mtimes.values())
    newest = [n for n, t in mtimes.items() if t == newest_time]
    largest = max(sizes, key=lambda n: (sizes[n], n))
    if len({hashes[n] for n in newest}) > 1:
        labels = ", ".join(copy_label(n) for n in newest)
        if all(sizes[n] < sizes[largest] for n in newest):
            return RuleResult(
                7,
                Status.RED,
                f"{labels} share the newest time with different content and are all smaller "
                f"than the largest copy, {copy_label(largest)} with {sizes[largest]:,} B",
            )
        return RuleResult(
            7, Status.YELLOW, f"{labels} share the newest time with different content"
        )
    newest_number = max(newest)
    if sizes[largest] > sizes[newest_number]:
        return RuleResult(
            7,
            Status.RED,
            f"newest {copy_label(newest_number)} has {sizes[newest_number]:,} B; "
            f"{copy_label(largest)} has {sizes[largest]:,} B",
        )
    return RuleResult(7, Status.GREEN, f"newest {copy_label(newest_number)} is also the largest")


def _content_rule(kept: int, contents: dict[int, FileContent]) -> RuleResult:
    """Rule 8: compare text by line and other nonempty content by hash.

    Args:
        kept: The kept copy's number.
        contents: What reading each copy gave, keyed by copy number.

    Returns:
        RuleResult: A warning for lost lines or differences we cannot compare as text.
    """
    lines = _lost_lines(kept, contents)
    latest = contents[kept]
    different = [
        copy_label(n)
        for n, other in contents.items()
        if other.sha256 != latest.sha256
        and "empty" not in (latest.kind, other.kind)
        and (latest.kind != "text" or other.kind != "text")
    ]
    if not different:
        return lines
    kind = "binary" if any(c.kind == "binary" for c in contents.values()) else "oversized"
    detail = f"{kind} content differs between ({kept}) and {', '.join(different)}"
    if lines.status is Status.YELLOW:
        detail = _with_note(lines.detail, detail)
    else:
        detail = _with_note(detail, _too_large(contents))
    return RuleResult(8, Status.YELLOW, detail)


def _lost_lines(kept: int, contents: dict[int, FileContent]) -> RuleResult:
    """Check that every non-blank line of the other text copies appears in the kept copy.

    Lines are compared exactly, so a line that was edited in the kept copy counts as lost. Lines
    are counted, not only listed: a line that another copy repeats more often than the kept
    copy does is lost once per missing repeat. Order does not matter, so a moved line is kept.

    Args:
        kept: The kept copy's number.
        contents: What reading each copy gave, keyed by copy number.

    Returns:
        RuleResult: Yellow when lines of other copies are missing from the kept copy, with the
            number of lost lines (each line once, at its largest shortfall in any copy) and
            the number for each copy; n/a when no text copies can be compared (empty and
            too-large copies are left out), and then naming the copies that were empty or too
            large. Names the copies that were too large to compare.
    """
    texts = _texts(contents)
    kept_text = texts.get(kept)
    others = {n: t for n, t in texts.items() if n != kept}
    skipped = _too_large(contents)
    if kept_text is None or not others:
        return RuleResult(8, Status.NA, _no_text(contents))
    kept_lines = Counter(kept_text.splitlines())
    lost = {
        n: Counter(line for line in text.splitlines() if line.strip()) - kept_lines
        for n, text in others.items()
    }
    lost_lines: Counter[str] = Counter()
    for missing in lost.values():
        lost_lines |= missing  # each line at its largest shortfall in any copy
    if not lost_lines:
        return RuleResult(
            8, Status.GREEN, _with_note(f"every line of the other copies is in ({kept})", skipped)
        )
    count = lost_lines.total()
    per_copy = ", ".join(
        f"{copy_label(n)}: {missing.total()}" for n, missing in lost.items() if missing
    )
    total = f"{count} line{'s' if count != 1 else ''}"
    detail = f"{total} of other copies not in ({kept}) ({per_copy})"
    return RuleResult(8, Status.YELLOW, _with_note(detail, skipped))


def _texts(contents: Mapping[int, FileContent]) -> dict[int, str]:
    """Collect the decoded text of the copies that rules 4, 5 and 8 compare.

    Args:
        contents: What reading each copy gave, keyed by copy number.

    Returns:
        dict[int, str]: Text per copy number, only for copies of kind text: binary, empty and
            too-large copies are left out.

    Raises:
        ValueError: If a text copy has lost its decoded text.
    """
    texts = {}
    for number, content in contents.items():
        if content.kind != "text":
            continue
        if content.text is None:
            raise ValueError(
                f"Checked text for {copy_label(number)} was released. Use GroupReport.results."
            )
        texts[number] = content.text
    return texts


def _no_text(contents: Mapping[int, FileContent]) -> str:
    """Say why a text rule had no text to compare among `contents`.

    Args:
        contents: What reading each copy gave, keyed by copy number; only the copies the rule
            looks at.

    Returns:
        str: The empty copies and the copies too large to compare, such as
            ``"(1) empty; (2) too large to compare"``; ``"not UTF-8 text"`` when there are
            none, because the copies are binary.
    """
    empty = ", ".join(copy_label(n) for n, c in contents.items() if c.kind == "empty")
    reasons = [f"{empty} empty"] if empty else []
    if too_large := _too_large(contents):
        reasons.append(too_large)
    return "; ".join(reasons) or "not UTF-8 text"


def _too_large(contents: Mapping[int, FileContent]) -> str:
    """Name the copies a text rule skipped because they are too large to compare.

    Args:
        contents: What reading each copy gave, keyed by copy number.

    Returns:
        str: For example ``"(1), (2) too large to compare"``, or an empty string.
    """
    labels = ", ".join(copy_label(n) for n, c in contents.items() if c.kind == "too large")
    return f"{labels} too large to compare" if labels else ""


def _with_note(detail: str, note: str) -> str:
    """Append a note to a rule's detail after a semicolon, if there is one."""
    return f"{detail}; {note}" if note else detail


def _changed_during_check(changed: list[int]) -> str:
    """Name the copies whose size or time differed from the scan, or changed while read.

    Args:
        changed: Their copy numbers.

    Returns:
        str: For example ``"plain, (2) changed during the check"``.
    """
    return ", ".join(copy_label(n) for n in changed) + " changed during the check"


def _safety_rule(group: Group, unreadable: list[int], changed: list[int]) -> RuleResult:
    """Rule 9: copies readable and unchanged, (max) not empty, no nesting, no shared number.

    Args:
        group: The group.
        unreadable: Copy numbers that could not be stat'ed or read.
        changed: Copy numbers whose size or time differed from the scan, or changed while read.

    Returns:
        RuleResult: Red with every reason that applies.
    """
    problems = []
    if unreadable:
        problems.append("could not read " + ", ".join(copy_label(n) for n in unreadable))
    if changed:
        problems.append(_changed_during_check(changed))
    if group.kept.size == 0:
        problems.append(f"({group.max_number}) is empty")
    if group.nested:
        problems.append("nested copies (the plain name of one group is a copy name of another)")
    if group.slot_collisions:
        taken = "; ".join(
            f"{copy_label(number)}: {', '.join(names)}"
            for number, names in group.slot_collisions.items()
        )
        problems.append(f"two files for one copy number ({taken})")
    if problems:
        return RuleResult(9, Status.RED, "; ".join(problems))
    return RuleResult(
        9, Status.GREEN, "readable, unchanged, not empty, not nested, one file per copy number"
    )


def _fails_rule_9(results: list[RuleResult]) -> bool:
    """Return True when the rule 9 result in `results` is red, which no review can accept.

    Args:
        results: A group's results.

    Returns:
        bool: Whether the group fails rule 9, whatever the reason.
    """
    return any(r.rule == 9 and r.status is Status.RED for r in results)


def _same_max_rule(scan: ScanResult) -> RuleResult:
    """Rule 1: every group has the same highest copy number.

    Args:
        scan: The scan.

    Returns:
        RuleResult: Yellow with the distribution when the highest numbers differ.
    """
    counts = Counter(group.max_number for group in scan.groups)
    if not counts:
        return RuleResult(1, Status.GREEN, "no groups")
    if len(counts) == 1:
        (number,) = counts
        return RuleResult(1, Status.GREEN, f"every group goes up to ({number})")
    distribution = ", ".join(
        f"({number}) in {count} group{'s' if count != 1 else ''}"
        for number, count in sorted(counts.items())
    )
    return RuleResult(1, Status.YELLOW, f"highest copy {distribution}")


def _numbered_folder_rule(group: Group, root: Path) -> RuleResult | None:
    """Rule 10 for one group: yellow when it lies inside a numbered folder below `root`.

    A numbered folder is often a duplicate of its plain-named sibling, so what it holds gets
    the same caution. The scanned folder itself never counts, even if its name looks numbered.

    Args:
        group: The group.
        root: The scanned folder.

    Returns:
        RuleResult | None: Yellow, naming the outermost numbered folder as a path relative to
            `root`; None when no folder between `root` and the group is numbered.
    """
    parts = group.folder.relative_to(root).parts
    for depth, part in enumerate(parts, start=1):
        if is_numbered_folder_name(part):
            folder = "/".join(parts[:depth])
            return RuleResult(10, Status.YELLOW, f"inside the numbered folder {folder}")
    return None


def _folders_rule(scan: ScanResult) -> RuleResult:
    """Rule 10: every folder could be listed and none is named like a numbered copy.

    Args:
        scan: The scan.

    Returns:
        RuleResult: Yellow when numbered folders exist (cleanup leaves them in place)
            or folders could not be listed (their files are missing from the report).
    """
    problems = []
    if scan.numbered_dirs:
        count = len(scan.numbered_dirs)
        folders = f"{count} numbered folder{'s' if count != 1 else ''}"
        problems.append(f"{folders} left in place by clean")
    if scan.unreadable_dirs:
        count = len(scan.unreadable_dirs)
        problems.append(f"{count} folder{'s' if count != 1 else ''} could not be listed")
    if problems:
        return RuleResult(10, Status.YELLOW, "; ".join(problems))
    return RuleResult(10, Status.GREEN, "every folder listed, none numbered")
