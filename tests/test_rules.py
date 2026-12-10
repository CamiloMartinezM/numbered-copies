"""Tests for the ten rules, group and folder reports, and accept files."""

import os
from pathlib import Path

import pytest

from numbered_copies import copies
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


def test_binary_files_mark_text_rules_na(tmp_path: Path) -> None:
    """Rules 4, 5 and 8 do not apply to files that are not UTF-8 text."""
    _ladder(tmp_path, "p.pdf", {0: (b"%PDF\xff\x00", 0), 1: (b"%PDF\xff\x00\x01", 10)})

    report = _evaluate(_group(tmp_path, "p.pdf"))

    assert [_status(report, rule) for rule in (4, 5, 8)] == [Status.NA] * 3
    assert report.verdict is Status.GREEN


def test_nul_padded_copies_are_binary_so_text_rules_are_na(tmp_path: Path) -> None:
    """Copies of NUL bytes are binary: rules 4, 5 and 8 do not compare them as text."""
    _ladder(tmp_path, "blob.bin", {0: (bytes(16), 0), 1: (bytes(32), 10)})

    report = _evaluate(_group(tmp_path, "blob.bin"))

    assert [_status(report, rule) for rule in (4, 5, 8)] == [Status.NA] * 3
    assert report.verdict is Status.GREEN


def test_text_plain_file_and_kept_copy_with_nul_byte_is_red(tmp_path: Path) -> None:
    """A text note whose newest copy contains a NUL byte is red, as for any binary kept copy."""
    _ladder(tmp_path, "a.md", {0: ("hello\n", 0), 1: (b"hello\n\x00more bytes", 10)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 4) is Status.RED
    assert _status(report, 5) is Status.RED


def test_empty_older_copy_is_not_a_kind_for_rules_4_and_5(tmp_path: Path) -> None:
    """An empty plain file next to a binary kept copy is a difference in size, not in content."""
    _ladder(tmp_path, "Paper.pdf", {0: (b"", 0), 1: (b"%PDF\xff\x00 real bytes", 10)})

    report = _evaluate(_group(tmp_path, "Paper.pdf"))

    assert _status(report, 4) is Status.NA
    assert _status(report, 5) is Status.NA
    assert report.verdict is Status.GREEN


def test_empty_kept_copy_is_red_for_rule_9_but_not_a_kind_for_rules_4_and_5(
    tmp_path: Path,
) -> None:
    """An empty kept copy next to a binary plain file only fails rule 9."""
    _ladder(tmp_path, "Paper.pdf", {0: (b"%PDF\xff\x00 real bytes", 0), 1: (b"", 10)})

    report = _evaluate(_group(tmp_path, "Paper.pdf"))

    assert _status(report, 4) is Status.NA
    assert _status(report, 5) is Status.NA
    assert _status(report, 9) is Status.RED


def test_empty_kept_copy_next_to_text_is_left_out_of_rules_4_5_and_8(tmp_path: Path) -> None:
    """An empty kept copy is not compared as text, so only rules 3 and 9 report it."""
    _ladder(tmp_path, "a.md", {0: ("hello\n", 0), 1: ("", 10)})

    report = _evaluate(_group(tmp_path))

    assert [_status(report, rule) for rule in (4, 5, 8)] == [Status.NA] * 3
    assert _status(report, 3) is Status.RED
    assert _status(report, 9) is Status.RED


def test_too_large_kept_copy_is_not_binary_for_rules_4_5_and_8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A text log whose newest copy grew past the size limit is not compared, and not red."""
    monkeypatch.setattr(copies, "TEXT_SIZE_LIMIT", 10)
    _ladder(tmp_path, "log.txt", {0: ("short\n", 0), 1: ("a much longer log\n", 10)})

    report = _evaluate(_group(tmp_path, "log.txt"))

    for rule in (4, 5, 8):
        assert _status(report, rule) is Status.NA
        assert "(1) too large to compare" in _detail(report, rule)
    assert report.verdict is Status.GREEN


def test_too_large_middle_copy_is_named_while_the_rest_is_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rules 5 and 8 still compare the copies they can read and name the one they skipped."""
    monkeypatch.setattr(copies, "TEXT_SIZE_LIMIT", 10)
    _ladder(tmp_path, "log.txt", {0: ("ab\n", 0), 1: ("x" * 20, 10), 2: ("ab\nc\n", 20)})

    report = _evaluate(_group(tmp_path, "log.txt"))

    assert _status(report, 4) is Status.GREEN
    assert "too large" not in _detail(report, 4)
    for rule in (5, 8):
        assert _status(report, rule) is Status.GREEN
        assert "(1) too large to compare" in _detail(report, rule)


def test_copy_rewritten_after_the_scan_is_red_for_rule_9_and_not_evaluated(
    tmp_path: Path,
) -> None:
    """A copy that changed between the scan and the read stops the group from being judged."""
    _ladder(tmp_path, "t.md", {0: ("one\n", 0), 1: ("one\ntwo\n", 10)})
    scan = scan_folder(tmp_path)
    _ladder(tmp_path, "t.md", {1: ("one\ntwo\nand a much longer new line\n", 20)})

    report = check_folder(scan).groups[0]

    assert _status(report, 9) is Status.RED
    assert "(1) changed during the check" in _detail(report, 9)
    assert all(_status(report, rule) is Status.NA for rule in (3, 4, 5, 6, 7, 8))
    assert "(1) changed during the check" in _detail(report, 3)
    assert report.verdict is Status.RED


def test_copy_with_a_new_time_only_is_changed_during_the_check(tmp_path: Path) -> None:
    """A different modification time alone, with the same size, counts as a change."""
    _ladder(tmp_path, "t.md", {0: ("one\n", 0), 1: ("two\n", 10)})
    scan = scan_folder(tmp_path)
    _ladder(tmp_path, "t.md", {1: ("two\n", 30)})

    report = check_folder(scan).groups[0]

    assert _status(report, 9) is Status.RED


def test_group_that_changed_during_the_check_cannot_be_accepted(tmp_path: Path) -> None:
    """An accept file lowers red results of rules 2 to 7 only, so rule 9 keeps the group red."""
    _ladder(tmp_path, "t.md", {0: ("one\n", 0), 1: ("one\ntwo\n", 10)})
    scan = scan_folder(tmp_path)
    _ladder(tmp_path, "t.md", {1: ("one\ntwo\nthree\n", 20)})
    reviewed = {"t.md": fingerprint(check_folder(scan).groups[0].contents)}

    report = check_folder(scan, accepted=reviewed).groups[0]

    assert _status(report, 9) is Status.RED
    assert report.verdict is Status.RED


def test_fresh_check_after_the_change_judges_the_group_normally(tmp_path: Path) -> None:
    """Scanning again after the change gives the usual results for the new state."""
    _ladder(tmp_path, "t.md", {0: ("one\n", 0), 1: ("one\ntwo\n", 10)})
    _ladder(tmp_path, "t.md", {1: ("one\ntwo\nthree\n", 20)})

    report = check_folder(scan_folder(tmp_path)).groups[0]

    assert report.verdict is Status.GREEN


def test_unreadable_and_changed_copies_are_both_named_by_rule_9(tmp_path: Path) -> None:
    """When one copy cannot be read and another changed, rule 9 names both reasons."""
    _ladder(tmp_path, "a.md", {0: ("a", 0), 1: ("ab", 10), 2: ("abc", 20)})
    group = _group(tmp_path)
    contents = {
        0: FileContent(sha256=None, text=None, error="PermissionError: denied"),
        1: FileContent(sha256=None, text=None, error=None, changed_during_check=True),
        2: read_content(group.copies[2].path),
    }

    report = evaluate_group(group, contents)

    assert "could not read plain" in _detail(report, 9)
    assert "(1) changed during the check" in _detail(report, 9)
    assert all(_status(report, rule) is Status.NA for rule in (3, 4, 5, 6, 7, 8))


def test_rule1_mixed_max_numbers_yellow(tmp_path: Path) -> None:
    """Different highest copy numbers across groups are a folder-level warning."""
    _ladder(tmp_path, "a.md", {0: ("a", 0), 1: ("ab", 10)})
    _ladder(tmp_path, "b.md", {0: ("a", 0), 1: ("ab", 10), 2: ("abc", 20)})

    report = check_folder(scan_folder(tmp_path))

    assert _status(report, 1) is Status.YELLOW
    detail = next(r.detail for r in report.global_results if r.rule == 1)
    assert "(1)" in detail
    assert "(2)" in detail


def test_rule10_numbered_dir_yellow(tmp_path: Path) -> None:
    """A numbered folder is reported as a folder-level warning."""
    (tmp_path / "Folder (1)").mkdir()

    report = check_folder(scan_folder(tmp_path))

    assert _status(report, 10) is Status.YELLOW
    assert report.verdict is Status.YELLOW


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


def test_binary_plain_file_replaced_by_text_kept_copy_is_red(tmp_path: Path) -> None:
    """An HTML error page saved under a PDF's name must not pass as the newer, larger version."""
    page = b"<html><body>404 Not Found, the document moved</body></html>"
    _ladder(tmp_path, "doc.pdf", {0: (b"%PDF\xff\xfe\x01", 0), 1: (page, 10)})

    report = _evaluate(_group(tmp_path, "doc.pdf"))

    assert _status(report, 4) is Status.RED
    assert _status(report, 5) is Status.RED
    assert "plain" in _detail(report, 5)
    assert report.verdict is Status.RED


def test_kind_change_in_rule_5_names_only_copies_of_the_other_kind(tmp_path: Path) -> None:
    """Empty copies are no kind: only the binary copy is named when the kept copy is text."""
    _ladder(
        tmp_path, "d.pdf", {0: (b"%PDF\xff\x00", 0), 1: (b"", 5), 2: (b"text of the new page", 10)}
    )

    report = _evaluate(_group(tmp_path, "d.pdf"))

    assert _status(report, 5) is Status.RED
    assert "plain" in _detail(report, 5)
    assert "(1)" not in _detail(report, 5)


def test_accepting_a_kind_change_turns_rules_4_and_5_yellow(tmp_path: Path) -> None:
    """A reviewed binary-to-text change can be accepted, like any other red result of 4 and 5."""
    _ladder(tmp_path, "doc.pdf", {0: (b"%PDF\xff\xfe\x01", 0), 1: (b"<html>moved</html>", 10)})

    report = _evaluate(_group(tmp_path, "doc.pdf"), accepted=True)

    assert _status(report, 4) is Status.YELLOW
    assert _status(report, 5) is Status.YELLOW
    assert report.verdict is Status.YELLOW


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
    """Return the detail of one rule in a group report.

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
