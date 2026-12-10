"""Tests for the ten rules, group and folder reports, and accept files."""

import os
from dataclasses import replace
from pathlib import Path

import pytest

from numbered_copies.copies import FileContent, Group, read_content, scan_folder
from numbered_copies.rules import (
    FolderReport,
    GroupReport,
    Status,
    check_folder,
    evaluate_group,
    fingerprint,
    format_time,
    read_accept_file,
    write_flagged,
)

T0 = 1_700_000_000 * 10**9  # a fixed modification time in nanoseconds


def test_clear_group_all_green(tmp_path: Path) -> None:
    """A growing, newer-numbered ladder passes every group rule."""
    _ladder(tmp_path, "a.md", {0: ("one\n", 0), 1: ("one\ntwo\n", 10), 2: ("one\ntwo\nx\n", 20)})

    report = _evaluate(_group(tmp_path))

    assert [r.rule for r in report.results] == [2, 3, 4, 5, 6, 7, 8, 9]
    assert all(r.status is Status.GREEN for r in report.results)
    assert report.verdict is Status.GREEN


def test_rule2_gap_and_missing_plain_red(tmp_path: Path) -> None:
    """A gap in the ladder or a missing plain file is red."""
    _ladder(tmp_path, "gap.md", {0: ("a", 0), 2: ("ab", 10)})
    _ladder(tmp_path, "noplain.md", {1: ("a", 0), 2: ("ab", 10)})

    gap = _evaluate(_group(tmp_path, "gap.md"))
    noplain = _evaluate(_group(tmp_path, "noplain.md"))

    assert _status(gap, 2) is Status.RED
    assert "(1)" in next(r.detail for r in gap.results if r.rule == 2)
    assert _status(noplain, 2) is Status.RED
    assert _status(noplain, 4) is Status.NA  # no plain file to compare with


def test_rule2_differing_spellings_red_and_acceptable(tmp_path: Path) -> None:
    """Names that differ in case make rule 2 red, naming the spellings; a review can accept it."""
    _ladder(tmp_path, "a.md", {0: ("a", 0), 1: ("ab", 10)})
    _ladder(tmp_path, "A.md", {2: ("abc", 20)})

    report = _evaluate(_group(tmp_path))
    accepted = _evaluate(_group(tmp_path), accepted=True)

    assert _status(report, 2) is Status.RED
    assert _detail(report, 2) == "spellings differ: a.md, A (2).md"
    assert report.verdict is Status.RED
    assert _status(accepted, 2) is Status.YELLOW
    assert _status(accepted, 9) is Status.GREEN
    assert accepted.verdict is Status.YELLOW


def test_rule3_kept_copy_smaller_red(tmp_path: Path) -> None:
    """A kept copy smaller than another copy is red."""
    _ladder(tmp_path, "a.md", {0: ("longer text", 0), 1: ("short", 10)})

    assert _status(_evaluate(_group(tmp_path)), 3) is Status.RED


def test_rule4_fewer_chars_than_plain_red(tmp_path: Path) -> None:
    """More bytes but fewer characters than the plain file fails rule 4, not rule 3."""
    _ladder(tmp_path, "a.md", {0: ("abcd", 0), 1: ("ééé", 10)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 3) is Status.GREEN  # 6 bytes >= 4 bytes
    assert _status(report, 4) is Status.RED  # 3 characters < 4 characters


def test_rule5_fewer_chars_than_any_red(tmp_path: Path) -> None:
    """Fewer characters than any other copy fails rule 5 even when rule 4 passes."""
    _ladder(tmp_path, "a.md", {0: ("ab", 0), 1: ("abcd", 10), 2: ("ééé", 20)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 4) is Status.GREEN
    assert _status(report, 5) is Status.RED


def test_rule6_older_kept_copy_red(tmp_path: Path) -> None:
    """Another copy newer than the kept copy is red."""
    _ladder(tmp_path, "a.md", {0: ("a", 0), 1: ("ab", 30), 2: ("abc", 20)})

    assert _status(_evaluate(_group(tmp_path)), 6) is Status.RED


def test_rule6_tie_with_different_content_yellow(tmp_path: Path) -> None:
    """Sharing the newest time with a different copy is ambiguous, so yellow."""
    _ladder(tmp_path, "a.md", {0: ("a", 0), 1: ("ab", 20), 2: ("abc", 20)})

    assert _status(_evaluate(_group(tmp_path)), 6) is Status.YELLOW


def test_rule6_tie_with_identical_content_green(tmp_path: Path) -> None:
    """Sharing the newest time with an identical copy is fine."""
    _ladder(tmp_path, "a.md", {0: ("a", 0), 1: ("abc", 20), 2: ("abc", 20)})

    assert _status(_evaluate(_group(tmp_path)), 6) is Status.GREEN


def test_rule7_newest_not_largest_red(tmp_path: Path) -> None:
    """The newest copy being smaller than another copy is red."""
    _ladder(tmp_path, "a.md", {0: ("0123456789", 0), 1: ("01234", 30), 2: ("0123456789AB", 20)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 6) is Status.RED
    assert _status(report, 7) is Status.RED


def test_rule8_lost_lines_yellow(tmp_path: Path) -> None:
    """A line found only in an older copy is a warning."""
    _ladder(tmp_path, "a.md", {0: ("a\nb\n", 0), 1: ("a\nc\nd\n", 10)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 8) is Status.YELLOW
    assert "1 line" in next(r.detail for r in report.results if r.rule == 8)
    assert report.verdict is Status.YELLOW


def test_unreadable_copy_is_red(tmp_path: Path) -> None:
    """An unreadable copy makes rule 9 red and leaves the content rules unevaluated."""
    _ladder(tmp_path, "a.md", {0: ("a", 0), 1: ("ab", 10)})
    group = _group(tmp_path)
    contents = {
        0: FileContent(sha256=None, text=None, error="PermissionError: denied"),
        1: read_content(group.copies[1].path),
    }

    report = evaluate_group(group, contents)

    assert _status(report, 9) is Status.RED
    assert all(_status(report, rule) is Status.NA for rule in (3, 4, 5, 6, 7, 8))


def test_empty_kept_copy_red(tmp_path: Path) -> None:
    """An empty kept copy is never safe to keep automatically."""
    _ladder(tmp_path, "a.md", {0: ("", 0), 1: ("", 10)})

    assert _status(_evaluate(_group(tmp_path)), 9) is Status.RED


def test_nested_group_red(tmp_path: Path) -> None:
    """Groups that share a file are red under rule 9."""
    (tmp_path / "a.md").write_text("a", encoding="utf-8")
    (tmp_path / "a (1).md").write_text("ab", encoding="utf-8")
    (tmp_path / "a (1) (1).md").write_text("abc", encoding="utf-8")

    for group in scan_folder(tmp_path).groups:
        assert _status(_evaluate(group), 9) is Status.RED


def test_two_files_in_one_ladder_slot_red_and_never_acceptable(tmp_path: Path) -> None:
    """A copy number claimed by two files makes rule 9 red, which a review cannot accept."""
    _ladder(tmp_path, "a.md", {0: ("a", 0), 1: ("ab", 10)})
    # On a case-sensitive file system, `A (1).md` would be a second file for slot 1.
    group = replace(_group(tmp_path), slot_collisions={1: ["A (1).md", "a (1).md"]})

    report = _evaluate(group)
    accepted = _evaluate(group, accepted=True)

    assert _status(report, 9) is Status.RED
    assert "(1): A (1).md, a (1).md" in _detail(report, 9)
    assert accepted.verdict is Status.RED
    assert _status(accepted, 9) is Status.RED


def test_same_number_in_both_compound_spellings_is_red(tmp_path: Path) -> None:
    """`archive (1).tar.gz` and `archive.tar (1).gz` compete for slot 1, which makes rule 9 red."""
    (tmp_path / "archive.tar.gz").write_bytes(b"a")
    (tmp_path / "archive (1).tar.gz").write_bytes(b"ab")
    (tmp_path / "archive.tar (1).gz").write_bytes(b"abc")

    report = _evaluate(_group(tmp_path, "archive.tar.gz"), accepted=True)

    assert _status(report, 9) is Status.RED
    assert "(1): archive (1).tar.gz, archive.tar (1).gz" in _detail(report, 9)
    assert report.verdict is Status.RED


def test_binary_files_mark_text_rules_na(tmp_path: Path) -> None:
    """Rules 4, 5 and 8 do not apply to files that are not UTF-8 text."""
    _ladder(tmp_path, "p.pdf", {0: (b"%PDF\xff\x00", 0), 1: (b"%PDF\xff\x00\x01", 10)})

    report = _evaluate(_group(tmp_path, "p.pdf"))

    assert [_status(report, rule) for rule in (4, 5, 8)] == [Status.NA] * 3
    assert report.verdict is Status.GREEN


def test_rule1_mixed_max_numbers_yellow(tmp_path: Path) -> None:
    """Different highest copy numbers across groups are a folder-level warning."""
    _ladder(tmp_path, "a.md", {0: ("a", 0), 1: ("ab", 10)})
    _ladder(tmp_path, "b.md", {0: ("a", 0), 1: ("ab", 10), 2: ("abc", 20)})

    report = check_folder(scan_folder(tmp_path))

    assert _status(report, 1) is Status.YELLOW
    detail = next(r.detail for r in report.global_results if r.rule == 1)
    assert "(1)" in detail
    assert "(2)" in detail


def test_lone_numbered_files_never_change_the_verdict(tmp_path: Path) -> None:
    """Lone numbered files are listed by the scan, but no rule judges them."""
    (tmp_path / "notes (1).md").write_text("x", encoding="utf-8")
    alone = check_folder(scan_folder(tmp_path))
    _ladder(tmp_path, "a.md", {0: ("a\n", 0), 1: ("a\nb\n", 10)})
    with_group = check_folder(scan_folder(tmp_path))

    assert alone.scan.lone_files == [tmp_path / "notes (1).md"]
    assert alone.verdict is Status.GREEN
    assert with_group.verdict is Status.GREEN
    assert [g.group.plain_name for g in with_group.groups] == ["a.md"]


def test_rule10_numbered_dir_yellow(tmp_path: Path) -> None:
    """A numbered folder is reported as a folder-level warning."""
    (tmp_path / "Folder (1)").mkdir()

    report = check_folder(scan_folder(tmp_path))

    assert _status(report, 10) is Status.YELLOW
    assert report.verdict is Status.YELLOW


def test_nested_groups_without_the_middle_file_are_red(tmp_path: Path) -> None:
    """Both groups are red under rule 9, though the file `a (2).md` between them is missing."""
    for number, name in enumerate(["a.md", "a (1).md", "a (2) (1).md", "a (2) (2).md"]):
        (tmp_path / name).write_text("x" * (number + 1), encoding="utf-8")

    reports = check_folder(scan_folder(tmp_path)).groups

    assert [r.group.plain_name for r in reports] == ["a (2).md", "a.md"]
    assert all(_status(r, 9) is Status.RED for r in reports)


def test_accepted_group_downgrades_rules_2_to_7_not_9(tmp_path: Path) -> None:
    """Accepting a reviewed group turns its red rules 2-7 yellow but keeps rule 9 red."""
    _ladder(tmp_path, "a.md", {0: ("longer text", 0), 1: ("short", 10)})
    (tmp_path / "n.md").write_text("a", encoding="utf-8")
    (tmp_path / "n (1).md").write_text("ab", encoding="utf-8")
    (tmp_path / "n (1) (1).md").write_text("abc", encoding="utf-8")

    smaller = _evaluate(_group(tmp_path), accepted=True)
    nested = _evaluate(_group(tmp_path, "n.md"), accepted=True)

    assert _status(smaller, 3) is Status.YELLOW
    assert smaller.verdict is Status.YELLOW
    assert _status(nested, 9) is Status.RED
    assert nested.verdict is Status.RED


def test_folder_verdict_and_counts(tmp_path: Path) -> None:
    """The folder verdict is the worst result, and counts add up per rule."""
    _ladder(tmp_path, "good.md", {0: ("a", 0), 1: ("ab", 10)})
    _ladder(tmp_path, "bad.md", {0: ("longer text", 0), 1: ("short", 10)})

    report = check_folder(scan_folder(tmp_path))

    assert report.verdict is Status.RED
    assert report.rule_counts()[3] == {Status.GREEN: 1, Status.RED: 1}
    assert report.rule_counts()[1] == {Status.GREEN: 1}


def test_write_flagged_starts_every_entry_commented_out(tmp_path: Path) -> None:
    """Accepting is opt-in: an unedited flagged file accepts nothing."""
    _ladder(tmp_path, "bad.md", {0: ("longer text", 0), 1: ("short", 10)})
    _ladder(tmp_path, "doc.md", {1: ("first document", 0), 2: ("another document", 10)})
    report = check_folder(scan_folder(tmp_path))
    flagged_file = tmp_path / "flagged.txt"

    count = write_flagged(report, flagged_file)

    assert count == 2
    assert read_accept_file(flagged_file) == {}


def test_accept_file_round_trip(tmp_path: Path) -> None:
    """An uncommented entry accepts exactly the group as it was when it was written."""
    _ladder(tmp_path / "sub", "bad.md", {0: ("longer text", 0), 1: ("short", 10)})
    _ladder(tmp_path, "good.md", {0: ("a\n", 0), 1: ("a\nb\n", 10)})
    report = check_folder(scan_folder(tmp_path))
    flagged_file = tmp_path / "flagged.txt"

    write_flagged(report, flagged_file)
    _uncomment(flagged_file, "sub/bad.md")
    accepted = read_accept_file(flagged_file)
    rechecked = check_folder(scan_folder(tmp_path), accepted=accepted)

    bad = report.groups[1]
    assert bad.group.relative_to(tmp_path) == "sub/bad.md"
    assert accepted == {"sub/bad.md": fingerprint(bad.contents)}
    assert rechecked.verdict is Status.YELLOW
    assert next(g for g in rechecked.groups if g.group.plain_name == "bad.md").accepted


def test_acceptance_is_tied_to_the_reviewed_copies(tmp_path: Path) -> None:
    """A group that changed after review (here a new copy) is no longer accepted."""
    _ladder(tmp_path, "a.md", {0: ("longer text", 0), 1: ("short", 10)})
    report = check_folder(scan_folder(tmp_path))
    accepted = {"a.md": fingerprint(report.groups[0].contents)}
    _ladder(tmp_path, "a.md", {2: ("x", 20)})

    rechecked = check_folder(scan_folder(tmp_path), accepted=accepted)

    assert not rechecked.groups[0].accepted
    assert rechecked.verdict is Status.RED


def test_accept_file_rejects_entries_without_fingerprint(tmp_path: Path) -> None:
    """A hand-written path without the reviewed fingerprint is an error, not an acceptance."""
    accept_file = tmp_path / "accept.txt"
    accept_file.write_text("# comment\n\nsub\\other.md\n", encoding="utf-8")

    with pytest.raises(ValueError, match="line 3"):
        read_accept_file(accept_file)


def test_kept_copy_not_text_while_others_are_is_red(tmp_path: Path) -> None:
    """A readable note replaced by bytes that are not UTF-8 text must not pass as clear."""
    _ladder(tmp_path, "a.md", {0: ("hello\n", 0), 1: (b"\xff\xfe\x00\x01 garbled bytes", 10)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 4) is Status.RED
    assert _status(report, 5) is Status.RED


def test_rule2_huge_copy_number_stays_short(tmp_path: Path) -> None:
    """A huge copy number gives a short rule 2 message instead of listing every gap."""
    _ladder(tmp_path, "Scan.pdf", {0: (b"%PDF a", 0), 3_000_000: (b"%PDF ab", 10)})

    report = _evaluate(_group(tmp_path, "Scan.pdf"))

    detail = next(r.detail for r in report.results if r.rule == 2)
    assert _status(report, 2) is Status.RED
    assert len(detail) < 200


def test_format_time_handles_times_before_1970() -> None:
    """Formatting a time before 1970 (which local-time conversion rejects on Windows) works."""
    assert format_time(-10 * 86_400 * 10**9).startswith("1969-12-22")
    assert format_time(T0).startswith("2023-11-")


def test_check_folder_survives_times_before_1970(tmp_path: Path) -> None:
    """A copy dated before 1970 is reported, not a crash."""
    _ladder(tmp_path, "a.md", {0: ("a\n", -20 * 86_400 - T0 // 10**9), 1: ("a\nb\n", 10)})

    report = check_folder(scan_folder(tmp_path))

    assert report.verdict is Status.GREEN


def _ladder(folder: Path, name: str, copies: dict[int, tuple[str | bytes, int]]) -> None:
    """Create a plain file and its copies with set contents and modification times.

    Args:
        folder: Folder to create the files in.
        name: Plain file name such as ``"a.md"``.
        copies: Copy number (0 for the plain file) mapped to ``(content, seconds after T0)``.
    """
    stem, dot, ext = name.rpartition(".")
    for number, (content, seconds) in copies.items():
        file_name = name if number == 0 else f"{stem} ({number}){dot}{ext}"
        path = folder / file_name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8", newline="")
        mtime = T0 + seconds * 10**9
        os.utime(path, ns=(mtime, mtime))


def _group(folder: Path, name: str = "a.md") -> Group:
    """Return the scanned group whose plain name is `name`.

    Args:
        folder: Scanned folder.
        name: Plain file name.

    Returns:
        Group: The matching group.
    """
    return next(g for g in scan_folder(folder).groups if g.plain_name == name)


def _evaluate(group: Group, *, accepted: bool = False) -> GroupReport:
    """Read every copy of `group` and evaluate the group rules.

    Args:
        group: Group to evaluate.
        accepted: Whether the user accepted the group after review.

    Returns:
        GroupReport: The evaluated report.
    """
    contents = {n: read_content(c.path) for n, c in group.copies.items()}
    return evaluate_group(group, contents, accepted=accepted)


def _status(report: GroupReport | FolderReport, rule: int) -> Status:
    """Return the status of one rule in a group or folder report.

    Args:
        report: Report to look in.
        rule: Rule number.

    Returns:
        Status: That rule's status.
    """
    results = report.results if isinstance(report, GroupReport) else report.global_results
    return next(r.status for r in results if r.rule == rule)


def _detail(report: GroupReport, rule: int) -> str:
    """Return the detail text of one rule in a group report.

    Args:
        report: Report to look in.
        rule: Rule number.

    Returns:
        str: That rule's detail.
    """
    return next(r.detail for r in report.results if r.rule == rule)


def _uncomment(path: Path, relative: str) -> None:
    """Accept one group in a flagged file by removing the comment mark from its entry.

    Args:
        path: The flagged file.
        relative: The group's relative path.
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text(
        "\n".join(
            line.removeprefix("# ") if line.endswith(f"  {relative}") else line for line in lines
        ),
        encoding="utf-8",
    )
