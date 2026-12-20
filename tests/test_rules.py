"""Tests for the ten rules, group and folder reports, and accept files."""

import os
import re
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from numbered_copies import copies, fileops
from numbered_copies.cleanup import plan_cleanup
from numbered_copies.copies import FileContent, Group, read_content, scan_folder
from numbered_copies.rules import (
    FolderReport,
    GroupReport,
    Review,
    Status,
    check_folder,
    evaluate_group,
    fingerprint,
    flagged_report,
    format_time,
    read_accept_file,
)
from tests.helpers import before_first_call, make_folder_link

T0 = 1_700_000_000 * 10**9  # a fixed modification time in nanoseconds
GROWING: dict[int, tuple[str | bytes, int]] = {0: ("a\n", 0), 1: ("a\nb\n", 10)}  # a clear group
FLAGGED: dict[int, tuple[str | bytes, int]] = {0: ("longer text", 0), 1: ("short", 10)}  # rule 3

# U+2028: `str.splitlines()` ends a line here, and a Windows file name may hold it.
LINE_SEPARATOR = chr(0x2028)

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows file names cannot hold these characters"
)
# Characters that `str.splitlines()` ends a line at, each with the visible escape that
# `flagged_report` generates instead. Windows file names may hold the first three; Linux and macOS
# names hold all of them.
LINE_ENDS = [
    pytest.param("\x85", r"\x85", id="next-line"),
    pytest.param(LINE_SEPARATOR, r"\u2028", id="line-separator"),
    pytest.param(chr(0x2029), r"\u2029", id="paragraph-separator"),
    pytest.param("\n", r"\n", marks=posix_only, id="line-feed"),
    pytest.param("\r", r"\r", marks=posix_only, id="carriage-return"),
    pytest.param("\v", r"\x0b", marks=posix_only, id="vertical-tab"),
    pytest.param("\f", r"\x0c", marks=posix_only, id="form-feed"),
    pytest.param("\x1c", r"\x1c", marks=posix_only, id="file-separator"),
    pytest.param("\x1d", r"\x1d", marks=posix_only, id="group-separator"),
    pytest.param("\x1e", r"\x1e", marks=posix_only, id="record-separator"),
]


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

    report = _evaluate(_group(tmp_path))

    assert _status(report, 6) is Status.RED
    assert _detail(report, 6) == (
        f"(1) is newer ({format_time(T0 + 30 * 10**9)}) than (2) ({format_time(T0 + 20 * 10**9)})"
    )


def test_rule6_tie_with_different_content_yellow(tmp_path: Path) -> None:
    """Sharing the newest time with a different copy is ambiguous, so yellow."""
    _ladder(tmp_path, "a.md", {0: ("a", 0), 1: ("ab", 20), 2: ("abc", 20)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 6) is Status.YELLOW
    assert _detail(report, 6) == "(2) shares its time with (1), whose content differs"


def test_rule6_tie_with_identical_content_green(tmp_path: Path) -> None:
    """Sharing the newest time with an identical copy is fine."""
    _ladder(tmp_path, "a.md", {0: ("a", 0), 1: ("abc", 20), 2: ("abc", 20)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 6) is Status.GREEN
    assert _detail(report, 6) == f"(2) is the newest ({format_time(T0 + 20 * 10**9)})"


def test_rule7_newest_not_largest_red(tmp_path: Path) -> None:
    """The newest copy being smaller than another copy is red."""
    _ladder(tmp_path, "a.md", {0: ("0123456789", 0), 1: ("01234", 30), 2: ("0123456789AB", 20)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 6) is Status.RED
    assert _status(report, 7) is Status.RED


def test_rule7_tie_where_every_tied_copy_is_smaller_red(tmp_path: Path) -> None:
    """Whichever tied copy is chosen as the newest, it is smaller than the largest copy."""
    _ladder(
        tmp_path,
        "r.md",
        {0: ("a much longer older text", 0), 1: ("tiny1", 20), 2: ("tiny2", 20)},
    )

    report = _evaluate(_group(tmp_path, "r.md"))

    detail = next(r.detail for r in report.results if r.rule == 7)
    assert _status(report, 7) is Status.RED
    assert "(1), (2)" in detail
    assert "24 B" in detail


def test_rule7_tie_with_a_tied_copy_as_large_as_the_largest_yellow(tmp_path: Path) -> None:
    """When the tie decides whether the newest copy is the largest, it is only a warning."""
    _ladder(tmp_path, "a.md", {0: ("aaaa", 0), 1: ("bbbb", 20), 2: ("cc", 20)})
    _ladder(tmp_path, "b.md", {0: ("ab", 0), 1: ("a", 20), 2: ("abc", 20)})

    equal = _evaluate(_group(tmp_path, "a.md"))  # (1) is as large as plain
    largest = _evaluate(_group(tmp_path, "b.md"))  # (2) is the largest copy

    assert _status(equal, 7) is Status.YELLOW
    assert _status(largest, 7) is Status.YELLOW


def test_rule7_tie_with_identical_content_is_judged_as_without_a_tie(tmp_path: Path) -> None:
    """Tied copies with the same content count as one newest copy, smaller than the plain file."""
    _ladder(tmp_path, "a.md", {0: ("a longer older text", 0), 1: ("tiny", 20), 2: ("tiny", 20)})

    detail = next(r.detail for r in _evaluate(_group(tmp_path)).results if r.rule == 7)

    assert detail.startswith("newest (2) has 4 B")


def test_rule7_tie_stays_acceptable(tmp_path: Path) -> None:
    """A reviewed group with a red rule 7 on a tie counts as yellow."""
    _ladder(tmp_path, "r.md", {0: ("a much longer older text", 0), 1: ("t1", 20), 2: ("t2", 20)})

    report = _evaluate(_group(tmp_path, "r.md"), accepted=True)

    detail = next(r.detail for r in report.results if r.rule == 7)
    assert _status(report, 7) is Status.YELLOW
    assert detail.startswith("accepted after review")


def test_rule8_lost_lines_yellow(tmp_path: Path) -> None:
    """A line found only in an older copy is a warning."""
    _ladder(tmp_path, "a.md", {0: ("a\nb\n", 0), 1: ("a\nc\nd\n", 10)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 8) is Status.YELLOW
    assert "1 line" in next(r.detail for r in report.results if r.rule == 8)
    assert report.verdict is Status.YELLOW


def test_rule8_counts_repeated_lines(tmp_path: Path) -> None:
    """A line the kept copy has fewer times than an older copy is lost once per missing repeat."""
    _ladder(
        tmp_path,
        "n.md",
        {0: ("# A\n- task\n# B\n- task\n", 0), 1: ("# A\n- task\n# B\nmore text\n", 10)},
    )
    _ladder(tmp_path, "m.md", {0: ("x\nx\nx\n", 0), 1: ("x\nnew text\n", 10)})

    one_missing = _evaluate(_group(tmp_path, "n.md"))
    two_missing = _evaluate(_group(tmp_path, "m.md"))

    assert _status(one_missing, 8) is Status.YELLOW
    assert _detail(one_missing, 8) == "1 line of other copies not in (1) (plain: 1)"
    assert one_missing.verdict is Status.YELLOW
    assert _detail(two_missing, 8) == "2 lines of other copies not in (1) (plain: 2)"


def test_rule8_stays_green_when_the_kept_copy_repeats_every_line_as_often(tmp_path: Path) -> None:
    """Moved lines and extra repeats in the kept copy lose nothing."""
    _ladder(
        tmp_path,
        "a.md",
        {0: ("---\nx\n\n---\ny\n", 0), 1: ("y\n---\n---\nx\nx\n---\nnew\n", 10)},
    )

    report = _evaluate(_group(tmp_path))

    assert _status(report, 8) is Status.GREEN
    assert report.verdict is Status.GREEN


def test_rule8_counts_a_shared_missing_repeat_once(tmp_path: Path) -> None:
    """Each line counts once in the total, at its largest shortfall in any copy."""
    _ladder(
        tmp_path,
        "a.md",
        {
            0: ("- task\n- task\n- task\n", 0),
            1: ("- task\n- task\nmore\n", 10),
            2: ("- task\nmore\nand more text\n", 20),
        },
    )

    detail = _detail(_evaluate(_group(tmp_path)), 8)

    assert detail == "2 lines of other copies not in (2) (plain: 2, (1): 1)"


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

    (checked,) = check_folder(scan_folder(tmp_path)).groups

    assert _status(checked, 9) is Status.RED
    assert evaluate_group(checked.group, checked.contents, accepted=True) == checked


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


def test_binary_files_warn_even_when_the_kept_copy_is_larger(tmp_path: Path) -> None:
    """Character counts do not apply, but the bytes differ."""
    _ladder(tmp_path, "p.pdf", {0: (b"%PDF\xff\x00", 0), 1: (b"%PDF\xff\x00\x01", 10)})

    report = _evaluate(_group(tmp_path, "p.pdf"))

    assert [_status(report, rule) for rule in (4, 5)] == [Status.NA] * 2
    assert _status(report, 8) is report.verdict is Status.YELLOW
    assert "binary" in _detail(report, 8)


@pytest.mark.parametrize("limit", [4, 100])
def test_identical_uncompared_bytes_add_no_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """Neither binary nor oversized files need a warning when all the hashes agree."""
    monkeypatch.setattr(copies, "TEXT_SIZE_LIMIT", limit)
    _ladder(tmp_path, "blob.bin", {0: (bytes(16), 0), 1: (bytes(16), 10)})

    (report,) = check_folder(scan_folder(tmp_path)).groups

    assert [_status(report, rule) for rule in (4, 5, 8)] == [Status.NA] * 3
    assert report.verdict is Status.GREEN
    assert evaluate_group(report.group, report.contents) == report


def test_text_plain_file_and_kept_copy_with_nul_byte_is_red(tmp_path: Path) -> None:
    """A text note whose newest copy contains a NUL byte is red, as for any binary kept copy."""
    _ladder(tmp_path, "a.md", {0: ("hello\n", 0), 1: (b"hello\n\x00more bytes", 10)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 4) is Status.RED
    assert _status(report, 5) is Status.RED


def test_empty_older_copy_is_left_out_of_rules_4_and_5(tmp_path: Path) -> None:
    """Rules 4 and 5 compare only text and binary copies, so an empty plain file is left out."""
    _ladder(tmp_path, "Paper.pdf", {0: (b"", 0), 1: (b"%PDF\xff\x00 real bytes", 10)})

    report = _evaluate(_group(tmp_path, "Paper.pdf"))

    assert _status(report, 4) is Status.NA
    assert _status(report, 5) is Status.NA
    assert report.verdict is Status.GREEN


def test_empty_kept_copy_is_red_for_rule_9_but_left_out_of_rules_4_and_5(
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
    assert [_detail(report, rule) for rule in (4, 5, 8)] == ["(1) empty"] * 3
    assert _status(report, 3) is Status.RED
    assert _status(report, 9) is Status.RED


def test_empty_plain_file_next_to_text_is_named_in_the_na_details(tmp_path: Path) -> None:
    """With nothing to compare because the plain file is empty, the detail says so."""
    _ladder(tmp_path, "a.md", {0: ("", 0), 1: ("hello\n", 10)})

    report = _evaluate(_group(tmp_path))

    assert [_status(report, rule) for rule in (4, 5, 8)] == [Status.NA] * 3
    assert [_detail(report, rule) for rule in (4, 5, 8)] == ["plain empty"] * 3


def test_too_large_kept_copy_warns_without_a_kind_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A text log whose newest copy grew past the size limit is not compared, and not red."""
    monkeypatch.setattr(copies, "TEXT_SIZE_LIMIT", 10)
    _ladder(tmp_path, "log.txt", {0: ("short\n", 0), 1: ("a much longer log\n", 10)})

    report = _evaluate(_group(tmp_path, "log.txt"))

    for rule in (4, 5):
        assert _status(report, rule) is Status.NA
        assert "(1) too large to compare" in _detail(report, rule)
    assert _status(report, 8) is report.verdict is Status.YELLOW
    assert "(1) too large to compare" in _detail(report, 8)


def test_too_large_middle_copy_is_named_while_the_rest_is_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rules 5 and 8 still compare the copies they can read and name the one they skipped."""
    monkeypatch.setattr(copies, "TEXT_SIZE_LIMIT", 10)
    _ladder(tmp_path, "log.txt", {0: ("ab\n", 0), 1: ("x" * 20, 10), 2: ("ab\nc\n", 20)})

    report = _evaluate(_group(tmp_path, "log.txt"))

    assert _status(report, 4) is Status.GREEN
    assert "too large" not in _detail(report, 4)
    assert _status(report, 5) is Status.GREEN
    assert _status(report, 8) is Status.YELLOW
    assert "(1) too large to compare" in _detail(report, 5)
    assert "(1) too large to compare" in _detail(report, 8)
    assert report.verdict is Status.RED


def test_rule_8_keeps_line_loss_counts_alongside_uncompared_differences(tmp_path: Path) -> None:
    """Both the missing lines and a differing binary copy matter in a mixed group."""
    _ladder(tmp_path, "a.md", {0: ("a\nb\n", 0), 1: (b"\x00", 10), 2: ("c\n", 20)})

    report = _evaluate(_group(tmp_path))

    assert _status(report, 5) is Status.RED
    assert _status(report, 8) is Status.YELLOW
    assert "2 lines of other copies not in (2) (plain: 2)" in _detail(report, 8)
    assert "binary" in _detail(report, 8)


@pytest.mark.parametrize(("plain", "kept"), [(b"\x00", "text"), ("text", b"\x00")])
def test_rule_5_names_skipped_files_even_when_text_and_binary_differ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plain: str | bytes, kept: str | bytes
) -> None:
    """A red kind change still explains that copy 1 was too large for comparison."""
    monkeypatch.setattr(copies, "TEXT_SIZE_LIMIT", 10)
    _ladder(tmp_path, "a.md", {0: (plain, 0), 1: ("x" * 20, 10), 2: (kept, 20)})
    report = _evaluate(_group(tmp_path))
    assert _status(report, 5) is Status.RED
    assert "UTF-8" in _detail(report, 5)
    assert "(1) too large to compare" in _detail(report, 5)


@pytest.mark.parametrize("entry", ["symlink", "directory after scan"])
def test_non_regular_copy_cannot_be_accepted(tmp_path: Path, entry: str) -> None:
    """Keep rule 9 red when the reviewed kept copy is no longer a regular file.

    The copy supplies no digest or text. Neither review nor trusted evidence
    can authorize cleanup. Re-evaluation must preserve the flagged result and
    an explicit `keep-all` decision must fail.

    Args:
        tmp_path: Parent of the scanned folder, trusted tree and symlink target.
        entry: Replace the kept copy with a symlink before scanning or with a
            directory between scanning and checking.
    """
    root = tmp_path / "scanned"
    reviewed = _reviewed_fingerprint(root)
    kept = root / "x (1).md"
    trusted = tmp_path / "trusted"
    _ladder(trusted, "x.md", {0: FLAGGED[1]})
    if entry == "symlink":
        target = kept.rename(tmp_path / "outside.md")
        try:
            kept.symlink_to(target)
        except OSError as error:
            pytest.skip(f"cannot create a file symlink here: {error}")
        scan = scan_folder(root)
        assert scan.groups[0].kept.size == kept.lstat().st_size
    else:
        scan = scan_folder(root)
        kept.unlink()
        kept.mkdir()

    report = check_folder(scan, accepted={"x.md": Review(reviewed)}, trust_from=trusted)

    (group,) = report.groups
    assert _status(group, 9) is Status.RED
    assert not group.acceptable
    assert group.acceptance is None
    assert group.contents[1].error
    assert group.contents[1].sha256 is None
    assert group.contents[1].text is None
    assert evaluate_group(group.group, group.contents, accepted=True) == group
    assert report.review_diagnostics.unsafe == ["x.md"]
    assert not plan_cleanup(report, skip_flagged=True, include_warned=True).selected
    with pytest.raises(ValueError, match="fails rule 9"):
        check_folder(scan, accepted={"x.md": Review(reviewed, keep_all=True)})


@pytest.mark.parametrize("when", ["before open", "after open"])
def test_replacement_during_open_cannot_supply_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """Reject a replacement plain file with the same bytes and modification time.

    Rule 9 must turn red. The check must withhold the digest and approval,
    leaving the group out of the cleanup plan.

    Args:
        tmp_path: Parent of the scanned folder, replacement and saved original.
        monkeypatch: Swap the file during the read of the reviewed group.
        when: Replace the name just before opening it or after opening it but
            before checking the descriptor.
    """
    root = tmp_path / "scanned"
    reviewed = _reviewed_fingerprint(root)
    plain = root / "x.md"
    _ladder(tmp_path, "replacement.md", {0: FLAGGED[0]})
    scan = scan_folder(root)

    def replace_plain() -> None:
        """Move the original aside and put the matching file under the plain name."""
        plain.rename(tmp_path / "saved.md")
        (tmp_path / "replacement.md").rename(plain)

    if when == "after open":
        before_first_call(monkeypatch, os, "fstat", replace_plain)
    elif sys.platform == "win32":
        before_first_call(monkeypatch, fileops, "windows_open", replace_plain)
    else:
        before_first_call(monkeypatch, os, "open", replace_plain)

    report = check_folder(scan, accepted={"x.md": Review(reviewed)})

    (group,) = report.groups
    assert (tmp_path / "saved.md").exists()
    assert _status(group, 9) is Status.RED
    assert group.acceptance is None
    assert group.contents[0].sha256 is None
    assert not plan_cleanup(report, skip_flagged=True, include_warned=True).selected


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
    assert evaluate_group(report.group, report.contents, accepted=True) == report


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
    reviewed = {"t.md": Review(fingerprint(check_folder(scan).groups[0].contents))}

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


def test_check_folder_releases_text_but_preserves_the_checked_results(tmp_path: Path) -> None:
    """Releasing the text leaves each group's rule results and fingerprint intact."""
    _ladder(tmp_path, "clear.md", GROWING)
    _ladder(tmp_path, "warned.md", {0: ("old", 0), 1: ("new", 10)})
    _ladder(tmp_path, "flagged.md", FLAGGED)

    report = check_folder(scan_folder(tmp_path))

    for checked in report.groups:
        original = _evaluate(checked.group)
        assert checked.results == original.results
        assert fingerprint(checked.contents) == fingerprint(original.contents)
        assert all(content.text is None for content in checked.contents.values())


@pytest.mark.parametrize(("kept", "characters"), [("😀x", 2), ("\ufeff", 0)])
def test_reevaluation_requires_the_checked_text(
    tmp_path: Path, kept: str, characters: int
) -> None:
    """Only retained text can reproduce the checked results after a later edit."""
    _ladder(tmp_path, "clear.md", GROWING)
    _ladder(tmp_path, "flagged.md", {0: ("abcd", 0), 1: (kept, 10)})
    scan = scan_folder(tmp_path)
    report = check_folder(scan)
    clear, flagged = report.groups
    _, retained = check_folder(scan, diff=True).groups
    _ladder(tmp_path, "flagged.md", {1: ("abcd\n", 10)})

    assert _status(flagged, 4) is _status(flagged, 5) is Status.RED
    assert _status(flagged, 8) is Status.YELLOW
    assert flagged.verdict is Status.RED
    assert [c.characters for c in flagged.contents.values()] == [4, characters]
    assert flagged.contents == {n: replace(c, text=None) for n, c in retained.contents.items()}
    assert flagged.results == retained.results
    with pytest.raises(ValueError, match="released"):
        evaluate_group(flagged.group, flagged.contents)
    assert evaluate_group(retained.group, retained.contents) == retained

    plan = plan_cleanup(report, skip_flagged=True)
    assert [item.report for item in plan.selected] == [clear]
    assert plan.flagged == [flagged]


def test_reevaluation_cannot_skip_a_released_middle_copy(tmp_path: Path) -> None:
    """Omitting just the longest text would hide the failure of rule 5."""
    _ladder(tmp_path, "a.md", {0: ("ab", 0), 1: ("abcd", 10), 2: ("ééé", 20)})
    (checked,) = check_folder(scan_folder(tmp_path), diff=True).groups
    partial = {**checked.contents, 1: replace(checked.contents[1], text=None)}

    assert _status(checked, 5) is Status.RED
    with pytest.raises(ValueError, match="released"):
        evaluate_group(checked.group, partial)


def test_diff_keeps_checked_text_for_warned_and_flagged_groups(tmp_path: Path) -> None:
    """Rule 10 alone can warrant a diff, and an empty kept copy can show deletions."""
    _ladder(tmp_path, "clear.md", GROWING)
    _ladder(tmp_path / "Folder (1)", "warned.md", GROWING)
    _ladder(tmp_path, "flagged.md", {0: ("old\n", 0), 1: ("", 10)})
    _ladder(tmp_path, "binary.md", {0: ("old\n", 0), 1: (b"\x00", 10)})

    report = check_folder(scan_folder(tmp_path), diff=True)
    (tmp_path / "flagged.md").write_bytes(b"later edit")

    texts = {g.group.plain_name: [c.text for c in g.contents.values()] for g in report.groups}
    assert texts == {
        "clear.md": [None, None],
        "warned.md": ["a\n", "a\nb\n"],
        "flagged.md": ["old\n", ""],
        "binary.md": [None, None],
    }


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


def test_rule10_warns_groups_inside_numbered_folders(tmp_path: Path) -> None:
    """A group in a numbered folder, or deeper inside one, is warned and the result names it."""
    _ladder(tmp_path / "Projects (1)", "f.md", GROWING)
    _ladder(tmp_path / "Projects (1)" / "sub", "f.md", GROWING)
    _ladder(tmp_path / "docs" / "Notes (2)" / "deep", "g.md", GROWING)
    _ladder(tmp_path, "plain.md", GROWING)

    report = check_folder(scan_folder(tmp_path))

    by_path = {g.group.relative_to(tmp_path): g for g in report.groups}
    details = {path: [r.detail for r in g.results if r.rule == 10] for path, g in by_path.items()}
    assert len(details["Projects (1)/f.md"]) == 1
    assert "Projects (1)" in details["Projects (1)/f.md"][0]
    assert "Projects (1)" in details["Projects (1)/sub/f.md"][0]
    assert "docs/Notes (2)" in details["docs/Notes (2)/deep/g.md"][0]
    for path in ("Projects (1)/f.md", "Projects (1)/sub/f.md", "docs/Notes (2)/deep/g.md"):
        assert _status(by_path[path], 10) is Status.YELLOW
        assert by_path[path].verdict is Status.YELLOW
    # A group outside numbered folders has the results it always had.
    assert [r.rule for r in by_path["plain.md"].results] == [2, 3, 4, 5, 6, 7, 8, 9]
    assert by_path["plain.md"].verdict is Status.GREEN


@pytest.mark.parametrize(
    "folder", ["1. Projects (1)", "D.v1 (1)", pytest.param("D.v1\np (1)", marks=posix_only)]
)
def test_rule10_warns_groups_inside_numbered_folders_with_a_dot(
    tmp_path: Path, folder: str
) -> None:
    """A dot before " (N)" does not hide a numbered folder from the folder or its groups."""
    _ladder(tmp_path / folder, "n.md", GROWING)
    _ladder(tmp_path / folder / "sub", "n.md", GROWING)

    report = check_folder(scan_folder(tmp_path))

    assert [d.name for d in report.scan.numbered_dirs] == [folder]
    assert plan_cleanup(report, skip_flagged=False).selected == []
    assert _status(report, 10) is Status.YELLOW
    assert len(report.groups) == 2
    for group in report.groups:
        assert _detail(group, 10) == f"inside the numbered folder {folder}"
        assert group.verdict is Status.YELLOW


@pytest.mark.parametrize(
    "folder",
    ["v1.2", "Report (final)", "1. Projects", pytest.param("D.v1 (1)\n", marks=posix_only)],
)
def test_rule10_leaves_groups_inside_other_folders_with_a_dot_clear(
    tmp_path: Path, folder: str
) -> None:
    """A folder whose name merely holds a dot or parentheses is not numbered."""
    _ladder(tmp_path / folder, "n.md", GROWING)

    report = check_folder(scan_folder(tmp_path))

    assert report.scan.numbered_dirs == []
    assert _status(report, 10) is Status.GREEN
    assert all(r.rule != 10 for r in report.groups[0].results)
    assert report.groups[0].verdict is Status.GREEN
    assert report.verdict is Status.GREEN


def test_rule10_does_not_warn_groups_of_a_numbered_scanned_folder(tmp_path: Path) -> None:
    """The scanned folder itself never counts, even if its own name looks numbered."""
    _ladder(tmp_path / "Projects (1)", "f.md", {0: ("a\n", 0), 1: ("a\nb\n", 10)})

    report = check_folder(scan_folder(tmp_path / "Projects (1)"))

    assert all(r.rule != 10 for r in report.groups[0].results)
    assert report.groups[0].verdict is Status.GREEN
    assert report.verdict is Status.GREEN


def test_rule10_counts_the_folder_result_and_each_warned_group(tmp_path: Path) -> None:
    """Rule 10 counts the folder's own result and one for each group in a numbered folder."""
    _ladder(tmp_path / "Projects (1)", "f.md", GROWING)
    _ladder(tmp_path / "Projects (1)", "g.md", GROWING)
    _ladder(tmp_path, "plain.md", GROWING)

    report = check_folder(scan_folder(tmp_path))

    assert report.rule_counts()[10] == {Status.YELLOW: 3}
    assert report.rule_counts()[2] == {Status.GREEN: 3}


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
    assert smaller.accepted
    assert not nested.accepted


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

    flagged = flagged_report(report)
    flagged_file.write_text(flagged.text, encoding="utf-8")

    assert (flagged.count, flagged.rule_9) == (2, 0)
    assert flagged.path_omissions == {}
    assert read_accept_file(flagged_file) == {}


def test_accept_file_round_trip(tmp_path: Path) -> None:
    """An uncommented entry accepts exactly the group as it was when it was written."""
    _ladder(tmp_path / "sub", "bad.md", {0: ("longer text", 0), 1: ("short", 10)})
    _ladder(tmp_path, "good.md", {0: ("a\n", 0), 1: ("a\nb\n", 10)})
    report = check_folder(scan_folder(tmp_path))
    flagged_file = tmp_path / "flagged.txt"

    flagged_file.write_text(flagged_report(report).text, encoding="utf-8")
    _uncomment(flagged_file, "sub/bad.md")
    accepted = read_accept_file(flagged_file)
    rechecked = check_folder(scan_folder(tmp_path), accepted=accepted)

    bad = report.groups[1]
    assert bad.group.relative_to(tmp_path) == "sub/bad.md"
    assert accepted == {"sub/bad.md": Review(fingerprint(bad.contents))}
    assert rechecked.verdict is Status.YELLOW
    assert next(g for g in rechecked.groups if g.group.plain_name == "bad.md").accepted


def test_write_flagged_writes_rule_9_groups_as_comments_only(tmp_path: Path) -> None:
    """A group that fails rule 9 gets its reasons and a note, but no entry to uncomment."""
    _ladder(tmp_path, "e.md", {0: ("", 0), 1: ("", 10)})
    _ladder(tmp_path, "bad.md", {0: ("longer text", 0), 1: ("short", 10)})
    report = check_folder(scan_folder(tmp_path))
    flagged_file = tmp_path / "flagged.txt"

    flagged = flagged_report(report)
    text = flagged.text
    flagged_file.write_text(re.sub(r"(?m)^# (?=[0-9a-f]{16}  )", "", text), encoding="utf-8")

    empty = next(g for g in report.groups if g.group.plain_name == "e.md")
    bad = next(g for g in report.groups if g.group.plain_name == "bad.md")
    assert (flagged.count, flagged.rule_9) == (2, 1)
    assert flagged.path_omissions == {}
    assert "rule 9: (1) is empty" in text
    assert re.search(r"cannot be accepted.*e\.md", text)
    assert fingerprint(empty.contents) not in text
    assert read_accept_file(flagged_file) == {"bad.md": Review(fingerprint(bad.contents))}


def test_a_line_end_in_a_file_name_cannot_smuggle_an_entry_into_the_flagged_file(
    tmp_path: Path,
) -> None:
    """A name that holds a line separator and then another group's entry accepts nothing."""
    fp = _reviewed_fingerprint(tmp_path)
    _ladder(tmp_path, f"y{LINE_SEPARATOR}{fp}  x.md", FLAGGED)
    flagged_file = tmp_path / "flagged.txt"

    text = flagged_report(check_folder(scan_folder(tmp_path))).text
    flagged_file.write_text(text, encoding="utf-8")
    accepted = read_accept_file(flagged_file)

    assert accepted == {}
    plan = plan_cleanup(check_folder(scan_folder(tmp_path), accepted=accepted), skip_flagged=True)
    assert plan.selected == []
    assert len(plan.flagged) == 2


def test_a_line_end_in_a_name_a_reason_quotes_cannot_smuggle_an_entry(tmp_path: Path) -> None:
    """The red results written above a group are comments whatever the names in them hold."""
    fp = _reviewed_fingerprint(tmp_path / "reviewed")
    scanned = tmp_path / "scanned"
    _ladder(scanned, f"a{LINE_SEPARATOR}{fp}  x.md", GROWING)
    _ladder(scanned, f"A{LINE_SEPARATOR}{fp}  x.md", {2: ("a\nb\nc\n", 20)})
    report = check_folder(scan_folder(scanned))
    flagged_file = tmp_path / "flagged.txt"

    flagged = flagged_report(report)
    text = flagged.text
    flagged_file.write_text(text, encoding="utf-8")

    assert (flagged.count, flagged.rule_9) == (1, 0)
    assert flagged.path_omissions == {"line separator": 1}
    assert "spellings differ" in text
    assert text.splitlines() == text.removesuffix("\n").split("\n")
    assert read_accept_file(flagged_file) == {}


def test_a_line_end_in_the_scanned_folders_path_cannot_smuggle_an_entry(tmp_path: Path) -> None:
    """The scanned folder's path, which heads the file, is a comment whatever it holds."""
    fp = _reviewed_fingerprint(tmp_path / "reviewed")
    scanned = tmp_path / f"sync{LINE_SEPARATOR}{fp}  x.md"
    _ladder(scanned, "x.md", FLAGGED)
    flagged_file = tmp_path / "flagged.txt"

    text = flagged_report(check_folder(scan_folder(scanned))).text
    flagged_file.write_text(text, encoding="utf-8")

    assert r"sync\u2028" in text
    assert text.splitlines() == text.removesuffix("\n").split("\n")
    assert read_accept_file(flagged_file) == {}


@pytest.mark.parametrize(("char", "escape"), LINE_ENDS)
def test_write_flagged_writes_a_group_with_a_line_end_in_its_path_as_comments_only(
    tmp_path: Path, char: str, escape: str
) -> None:
    """Such a group has no entry to uncomment, whichever character ends the line."""
    _ladder(tmp_path, "bad.md", FLAGGED)
    _ladder(tmp_path / f"dir{char}name", "bad.md", FLAGGED)
    report = check_folder(scan_folder(tmp_path))
    flagged_file = tmp_path / "flagged.txt"

    flagged = flagged_report(report)
    text = flagged.text
    flagged_file.write_text(text, encoding="utf-8")
    unedited = read_accept_file(flagged_file)
    flagged_file.write_text(re.sub(r"(?m)^# (?=[0-9a-f]{16}  )", "", text), encoding="utf-8")

    plain = next(g for g in report.groups if g.group.relative_to(tmp_path) == "bad.md")
    assert (flagged.count, flagged.rule_9) == (2, 0)
    assert flagged.path_omissions == {"line separator": 1}
    assert text.splitlines() == text.removesuffix("\n").split("\n")
    assert re.search(rf"cannot be accepted.*dir{re.escape(escape)}name/bad\.md", text)
    assert unedited == {}
    assert read_accept_file(flagged_file) == {"bad.md": Review(fingerprint(plain.contents))}


def test_hand_written_entry_does_not_accept_a_group_that_fails_rule_9(tmp_path: Path) -> None:
    """An entry typed in for a group that fails rule 9 leaves it unaccepted, flagged, and named."""
    _ladder(tmp_path, "e.md", {0: ("", 0), 1: ("", 10)})
    first = check_folder(scan_folder(tmp_path))
    entry = {"e.md": Review(fingerprint(first.groups[0].contents))}

    rechecked = check_folder(scan_folder(tmp_path), accepted=entry)

    (group,) = rechecked.groups
    assert not group.accepted
    assert not group.acceptable
    assert group.verdict is Status.RED
    assert rechecked.verdict is Status.RED


def test_group_is_acceptable_unless_it_fails_rule_9(tmp_path: Path) -> None:
    """Only a red rule 9 makes a flagged group impossible to accept."""
    _ladder(tmp_path, "bad.md", {0: ("longer text", 0), 1: ("short", 10)})
    _ladder(tmp_path, "e.md", {0: ("", 0), 1: ("", 10)})

    assert _evaluate(_group(tmp_path, "bad.md")).acceptable
    assert not _evaluate(_group(tmp_path, "e.md")).acceptable


def test_acceptance_is_tied_to_the_reviewed_copies(tmp_path: Path) -> None:
    """A group that changed after review (here a new copy) is no longer accepted."""
    _ladder(tmp_path, "a.md", {0: ("longer text", 0), 1: ("short", 10)})
    report = check_folder(scan_folder(tmp_path))
    accepted = {"a.md": Review(fingerprint(report.groups[0].contents))}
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


def test_accept_file_keeps_paths_exactly_as_written(tmp_path: Path) -> None:
    """Spaces at either end of a path belong to the path; spaces before the fingerprint do not."""
    fp = "0123456789abcdef"
    accept_file = tmp_path / "accept.txt"
    accept_file.write_text(
        f"# comment\n\n   # indented comment\n{fp}  docs/ends with space.md \n"
        f"{fp}   lead.md\n {fp}  docs/a.md\n\t{fp}  sub/b.md\r\n",
        encoding="utf-8",
        newline="",
    )

    assert read_accept_file(accept_file) == {
        "docs/ends with space.md ": Review(fp),
        " lead.md": Review(fp),
        "docs/a.md": Review(fp),
        "sub/b.md": Review(fp),
    }


def test_bare_terminal_cr_belongs_to_the_accepted_path(tmp_path: Path) -> None:
    """An unterminated entry cannot turn a different name into an acceptance for x.md."""
    fp = _reviewed_fingerprint(tmp_path)
    accept_file = tmp_path / "accept.txt"
    accept_file.write_bytes(f"# comment\r\n{fp}  x.md\r".encode())
    entries = read_accept_file(accept_file)
    assert entries == {"x.md\r": Review(fp)}
    report = check_folder(scan_folder(tmp_path), accepted=entries)
    assert report.verdict is Status.RED
    assert not report.groups[0].accepted


@pytest.mark.skipif(sys.platform != "win32", reason="Windows accepts both separators")
@pytest.mark.parametrize("relative", ["sub/a.md", r"sub\a.md"])
@pytest.mark.parametrize("prefix", ["", "keep-all "])
def test_windows_review_accepts_both_separators(
    tmp_path: Path, relative: str, prefix: str
) -> None:
    """Either slash style selects the nested group for either review decision."""
    _ladder(tmp_path / "sub", "a.md", FLAGGED)
    scan = scan_folder(tmp_path)
    fp = fingerprint(check_folder(scan).groups[0].contents)
    review = tmp_path / "review.txt"
    review.write_bytes(f"{prefix}{fp}  {relative}\r\n".encode())

    (group,) = check_folder(scan, accepted=read_accept_file(review)).groups

    assert group.accepted
    assert group.keep_all == bool(prefix)


@posix_only
@pytest.mark.parametrize("prefix", ["", "keep-all "])
def test_only_the_nested_group_has_a_review_entry(tmp_path: Path, prefix: str) -> None:
    """Even with identical histories, reviewing every offered entry leaves the literal name out."""
    _ladder(tmp_path, r"sub\a.md", FLAGGED)
    _ladder(tmp_path / "sub", "a.md", FLAGGED)
    scan = scan_folder(tmp_path)
    report = check_folder(scan)
    output = flagged_report(report)
    text = output.text
    review = tmp_path / "review.txt"
    review.write_text(text, encoding="utf-8")

    assert (output.count, output.rule_9) == (2, 0)
    assert output.path_omissions == {"backslash": 1}
    assert re.search(r"^# .*backslash.*sub\\a\.md$", text, re.MULTILINE)
    assert read_accept_file(review) == {}
    edited = re.sub(r"(?m)^# (?=[0-9a-f]{16}  )", prefix, text)
    review.write_text(edited, encoding="utf-8")
    accepted = read_accept_file(review)
    assert list(accepted) == ["sub/a.md"]
    plan = plan_cleanup(check_folder(scan, accepted=accepted), skip_flagged=True)

    (selected,) = plan.selected
    (flagged,) = plan.flagged
    assert selected.report.group.relative_to(tmp_path) == "sub/a.md"
    assert selected.report.keep_all == bool(prefix)
    assert flagged.group.relative_to(tmp_path) == r"sub\a.md"


@pytest.mark.parametrize("with_group", [False, True])
def test_check_folder_refuses_overlapping_roots(tmp_path: Path, *, with_group: bool) -> None:
    """Even matching bytes in a parent or child cannot supply independent evidence."""
    root = tmp_path / "scanned"
    child = root / "trusted"
    child.mkdir(parents=True)
    sibling = tmp_path / "other"
    sibling.mkdir()
    if with_group:
        _ladder(root, "x.md", FLAGGED)
        _ladder(child, "x.md", {0: FLAGGED[1]})
        _ladder(tmp_path, "x.md", {0: FLAGGED[1]})
    scan = scan_folder(root)

    for trusted in (root, child, tmp_path, sibling / ".." / root.name):
        with pytest.raises(fileops.TrustFromError, match="separate folders"):
            check_folder(scan, trust_from=trusted)


def test_check_folder_refuses_linked_roots(tmp_path: Path) -> None:
    """Reject a symlink or junction in either root even when there are no groups."""
    root, trusted = tmp_path / "scanned", tmp_path / "trusted"
    root.mkdir()
    trusted.mkdir()
    alias = tmp_path / "alias"
    make_folder_link(alias, root)

    with pytest.raises(fileops.TrustFromError, match="without links"):
        check_folder(scan_folder(alias), trust_from=trusted)
    with pytest.raises(fileops.TrustFromError, match="without links"):
        check_folder(scan_folder(trusted), trust_from=alias)


def test_check_folder_accepts_independent_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A matching separate source can settle a flagged group and authorize cleanup."""
    root, trusted = tmp_path / "scanned", tmp_path / "trusted"
    _ladder(root, "x.md", FLAGGED)
    _ladder(trusted, "x.md", {0: FLAGGED[1]})
    scan = scan_folder(root)
    assert check_folder(scan).verdict is Status.RED

    monkeypatch.chdir(tmp_path)
    report = check_folder(scan, trust_from=Path("trusted"))

    (group,) = report.groups
    assert group.accepted
    assert group.trusted_path == trusted / "x.md"
    plan = plan_cleanup(report, skip_flagged=False)
    assert plan.trust_from == trusted
    (selected,) = plan.selected
    assert selected.report == group


@posix_only
def test_trust_from_still_matches_only_the_exact_literal_name(tmp_path: Path) -> None:
    """Independent evidence uses the actual file name without interpreting review entries."""
    root, trusted = tmp_path / "scanned", tmp_path / "trusted"
    _ladder(root, r"sub\a.md", FLAGGED)
    _ladder(root / "sub", "a.md", FLAGGED)
    _ladder(trusted, r"sub\a.md", {0: FLAGGED[1]})

    report = check_folder(scan_folder(root), trust_from=trusted)

    assert [g.group.relative_to(root) for g in report.groups if g.accepted] == [r"sub\a.md"]


def test_accept_file_reads_windows_line_ends(tmp_path: Path) -> None:
    r"""A file saved with `\r\n` line ends gives the same paths as one with `\n`."""
    fp = "0123456789abcdef"
    accept_file = tmp_path / "accept.txt"
    accept_file.write_bytes(f"# comment\r\n\r\n{fp}  docs/a.md\r\n{fp}  b.md \r\n".encode())

    assert read_accept_file(accept_file) == {"docs/a.md": Review(fp), "b.md ": Review(fp)}


def test_accept_file_lines_end_only_at_a_line_feed(tmp_path: Path) -> None:
    """The other characters `str.splitlines()` ends a line at stay inside their line."""
    fp = "0123456789abcdef"
    other_line_ends = "\r\v\f\x1c\x1d\x1e\x85" + LINE_SEPARATOR + chr(0x2029)
    accept_file = tmp_path / "accept.txt"
    accept_file.write_bytes(
        f"# note{other_line_ends}{fp}  x.md\n{fp}  y.md\n# {other_line_ends}\n".encode()
    )

    assert read_accept_file(accept_file) == {"y.md": Review(fp)}


@pytest.mark.parametrize(
    "line",
    [
        "0123456789abcdef docs/a.md",  # one space, not the two flagged_report emits
        "0123456789abcdef\tdocs/a.md",
        "0123456789abcdef  ",  # no path
        "0123456789abcdef      ",  # only spaces
        "0123456789abcde  docs/a.md",  # 15 digits
        "0123456789ABCDEF  docs/a.md",  # not lower-case hex
    ],
)
def test_accept_file_rejects_malformed_lines_with_their_number(tmp_path: Path, line: str) -> None:
    """A line that is not a comment or `<fingerprint>  <path>` is an error naming its line."""
    accept_file = tmp_path / "accept.txt"
    accept_file.write_text(f"# comment\n{line}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="line 2"):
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
    """Rule 5 compares only text and binary copies, so only the binary copy is named."""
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


def _reviewed_fingerprint(folder: Path) -> str:
    """Create the flagged group ``x.md`` and return the fingerprint a review of it records.

    Args:
        folder: Folder to create the group in.

    Returns:
        str: The group's fingerprint.
    """
    _ladder(folder, "x.md", FLAGGED)
    return fingerprint(check_folder(scan_folder(folder)).groups[0].contents)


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
