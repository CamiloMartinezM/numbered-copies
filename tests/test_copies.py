"""Tests for copy-name parsing, grouping, and content reading."""

import hashlib
import os
from pathlib import Path

import pytest

from numbered_copies import copies
from numbered_copies.cleanup import plan_cleanup
from numbered_copies.copies import (
    is_numbered_folder_name,
    parse_copy_name,
    read_content,
    scan_folder,
)
from numbered_copies.rules import check_folder
from tests.helpers import make_folder_link

EN_DASH = chr(0x2013)  # a non-ASCII character common in note titles


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("AGENTS (2).md", ("AGENTS.md", 2)),
        ("AGENTS (1).md", ("AGENTS.md", 1)),
        (f"Q1{EN_DASH}Q2 report (1).md", (f"Q1{EN_DASH}Q2 report.md", 1)),
        ("archive.tar (1).gz", ("archive.tar.gz", 1)),
        ("README (1)", ("README", 1)),
        (".gitignore (1)", (".gitignore", 1)),
        ("f(x) (1).md", ("f(x).md", 1)),
        ("a (1) (1).md", ("a (1).md", 1)),
        ("archive (1).tar.gz", ("archive.tar.gz", 1)),
        ("archive (2).tar.bz2", ("archive.tar.bz2", 2)),
        ("archive (3).tar.xz", ("archive.tar.xz", 3)),
        ("archive (10).tar.zst", ("archive.tar.zst", 10)),
        ("Archive (1).TAR.GZ", ("Archive.TAR.GZ", 1)),
        ("archive (1) (2).tar.gz", ("archive (1).tar.gz", 2)),
        ("v1.2 (1).txt", ("v1.2.txt", 1)),
        ("Report (12).pdf", ("Report.pdf", 12)),
        ("x (1).m\nd", ("x.m\nd", 1)),
        ("x (1).md\n", ("x.md\n", 1)),
        ("x.tar (1).gz\n", ("x.tar.gz\n", 1)),
        ("AGENTS.md", None),
        ("Report (final).md", None),
        ("x (01).md", None),
        ("x (0).md", None),
        ("name(1).md", None),
        ("(1).md", None),
        (" (1).md", None),
        ("x (1) .md", None),
        ("x\ny (1).md", None),
        ("x (1)\n.md", None),
        ("x (1)\n", None),
        ("x (1).tar.gz\n", None),
        ("archive.tar.gz", None),
        ("report (1).final.pdf", None),
        ("archive (1).tar.7z", None),
        ("archive (1).tar", ("archive.tar", 1)),
        ("archive (0).tar.gz", None),
        ("archive (01).tar.gz", None),
        ("(1).tar.gz", None),
    ],
)
def test_parse_copy_name_cases(name: str, expected: tuple[str, int] | None) -> None:
    """Only `stem (N).ext` with N >= 1, no leading zero, and one space counts as a copy."""
    assert parse_copy_name(name) == expected


def test_copy_suffix_keeps_a_line_feed_after_an_archive_extension() -> None:
    """A line feed after .tar.gz makes the last extension the only suffix."""
    assert copies.copy_suffix("x.tar.gz\n") == ".gz\n"


@pytest.mark.parametrize(
    "name",
    [
        "Projects (1)",
        "1. Projects (1)",
        "D.v1 (1)",
        "D.v1\np (1)",
        "v1.2 (1)",
        "Holiday (2001)",
        # Names that `parse_copy_name` reads as copies stay numbered folders.
        "Report (1).pdf",
        "archive (1).tar.gz",
    ],
)
def test_numbered_folder_names(name: str) -> None:
    """A folder is numbered when its whole name ends in " (N)", whatever dots come before."""
    assert is_numbered_folder_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "v1.2",
        "Report (final)",
        "1. Projects",
        "Projects (0)",
        "Projects (01)",
        "Projects(1)",
        "Projects (1) ",
        "D.v1 (1)\n",
        "Projects (1)\n",
        "(1)",
    ],
)
def test_other_folder_names_are_not_numbered(name: str) -> None:
    """A dot or parentheses alone, a bad number, or a missing space does not make a number."""
    assert not is_numbered_folder_name(name)


def test_scan_groups_ladder_and_plain_file(tmp_path: Path) -> None:
    """Copies group with their plain file per folder; unrelated files stay out."""
    _write(tmp_path / "a.md", "a0")
    _write(tmp_path / "a (1).md", "a1")
    _write(tmp_path / "a (2).md", "a22")
    _write(tmp_path / "b.txt")
    _write(tmp_path / "sub" / "c.md")
    _write(tmp_path / "sub" / "c (1).md")

    scan = scan_folder(tmp_path)

    assert scan.files_scanned == 6
    assert [g.relative_to(tmp_path) for g in scan.groups] == ["a.md", "sub/c.md"]
    group_a = scan.groups[0]
    assert sorted(group_a.copies) == [0, 1, 2]
    assert group_a.max_number == 2
    assert group_a.kept.path == tmp_path / "a (2).md"
    assert group_a.plain_path == tmp_path / "a.md"
    assert group_a.kept.size == 3
    assert group_a.kept.mtime_ns == os.stat(tmp_path / "a (2).md").st_mtime_ns
    assert not group_a.nested


def test_scan_ignores_lone_plain_files(tmp_path: Path) -> None:
    """A folder without numbered copies has no groups."""
    _write(tmp_path / "a.md")
    _write(tmp_path / "Report (final).md")

    assert scan_folder(tmp_path).groups == []


@pytest.mark.skipif(os.name != "posix", reason="Windows file names cannot contain line feeds")
def test_scan_does_not_drop_line_feeds_to_form_groups(tmp_path: Path) -> None:
    """Unrelated files must stay out of cleanup even when the plain names exist."""
    for name in ("x.md", "x (1)\n.md", "x", "x (1)\n", "x.tar.gz", "x (1).tar.gz\n"):
        _write(tmp_path / name)

    scan = scan_folder(tmp_path)

    assert scan.files_scanned == 6
    assert scan.groups == []
    assert scan.lone_files == []
    assert plan_cleanup(check_folder(scan), skip_flagged=False).selected == []


def test_scan_lone_copy_forms_group_without_plain_file(tmp_path: Path) -> None:
    """Copies whose plain file is missing still form a group, without number 0."""
    _write(tmp_path / "x (1).md")
    _write(tmp_path / "x (2).md")

    (group,) = scan_folder(tmp_path).groups

    assert group.plain_name == "x.md"
    assert sorted(group.copies) == [1, 2]


def test_scan_ignores_lone_numbered_file_without_siblings(tmp_path: Path) -> None:
    """A single numbered name with no plain file and no other copy is not a group."""
    _write(tmp_path / "Report (1).pdf")
    _write(tmp_path / "Holiday (2001).md")

    assert scan_folder(tmp_path).groups == []


def test_scan_lists_lone_numbered_files(tmp_path: Path) -> None:
    """A numbered file with no plain file and no sibling copy is reported, not grouped."""
    _write(tmp_path / "notes (1).md")
    _write(tmp_path / "sub" / "archive (2).tar.gz")
    _write(tmp_path / "Budget (2019) (1).md")
    _write(tmp_path / "todo.txt")

    scan = scan_folder(tmp_path)

    assert scan.groups == []
    assert scan.lone_files == [
        tmp_path / "Budget (2019) (1).md",
        tmp_path / "notes (1).md",
        tmp_path / "sub" / "archive (2).tar.gz",
    ]


def test_scan_lone_files_below_1000_only(tmp_path: Path) -> None:
    """Numbers from 1000 up look like years, so such a name alone is not reported."""
    _write(tmp_path / "Report (999).md")
    _write(tmp_path / "Summary (1000).md")
    _write(tmp_path / "Holiday (2001).md")

    assert scan_folder(tmp_path).lone_files == [tmp_path / "Report (999).md"]


def test_scan_numbered_files_of_a_group_are_not_lone(tmp_path: Path) -> None:
    """A file with a plain file or a sibling copy, in any spelling, belongs to a group."""
    _write(tmp_path / "a.md")
    _write(tmp_path / "a (1).md")
    _write(tmp_path / "Notes (1).md")
    _write(tmp_path / "notes (2).md")
    _write(tmp_path / "Report (5).md")
    _write(tmp_path / "Report (5) (1).md")

    scan = scan_folder(tmp_path)

    assert len(scan.groups) == 3
    assert scan.lone_files == []


def test_year_like_names_do_not_nest_real_copies(tmp_path: Path) -> None:
    """A duplicate of a year-titled note is a normal group, not nested with a phantom group."""
    _write(tmp_path / "Budget (2019).md", "v1")
    _write(tmp_path / "Budget (2019) (1).md", "v2")

    (group,) = scan_folder(tmp_path).groups

    assert group.plain_name == "Budget (2019).md"
    assert not group.nested


def test_scan_marks_nested_groups(tmp_path: Path) -> None:
    """A file that is a copy in one group and the plain file of another nests both groups."""
    _write(tmp_path / "a.md")
    _write(tmp_path / "a (1).md")
    _write(tmp_path / "a (1) (1).md")
    _write(tmp_path / "b.md")
    _write(tmp_path / "b (1).md")

    groups = {g.relative_to(tmp_path): g for g in scan_folder(tmp_path).groups}

    assert sorted(groups) == ["a (1).md", "a.md", "b.md"]
    assert groups["a.md"].nested
    assert groups["a (1).md"].nested
    assert not groups["b.md"].nested


def test_scan_marks_nested_groups_when_the_middle_file_is_missing(tmp_path: Path) -> None:
    """A group whose plain name is a copy name of another group nests both, file or not."""
    for name in ["a.md", "a (1).md", "a (2) (1).md", "a (2) (2).md"]:
        _write(tmp_path / name)

    groups = {g.plain_name: g for g in scan_folder(tmp_path).groups}

    assert sorted(groups) == ["a (2).md", "a.md"]
    assert groups["a.md"].nested
    assert groups["a (2).md"].nested


def test_scan_copies_of_a_missing_copy_alone_are_not_nested(tmp_path: Path) -> None:
    """Without a group for `a.md`, the group `a (2).md` stands alone."""
    _write(tmp_path / "a (2) (1).md")
    _write(tmp_path / "a (2) (2).md")

    (group,) = scan_folder(tmp_path).groups

    assert group.plain_name == "a (2).md"
    assert not group.nested


def test_scan_nesting_compares_names_ignoring_case(tmp_path: Path) -> None:
    """Nesting uses the same case-insensitive names as grouping."""
    for name in ["a.md", "a (1).md", "A (2) (1).md", "A (2) (2).md"]:
        _write(tmp_path / name)

    groups = scan_folder(tmp_path).groups

    assert [g.nested for g in groups] == [True, True]


def test_scan_groups_names_that_differ_in_case(tmp_path: Path) -> None:
    """Plain names are compared ignoring case, so one group collects every spelling."""
    _write(tmp_path / "a.md", "a0")
    _write(tmp_path / "a (1).md", "a1")
    _write(tmp_path / "A (2).md", "a22")

    (group,) = scan_folder(tmp_path).groups

    assert group.plain_name == "a.md"
    assert sorted(group.copies) == [0, 1, 2]
    assert group.kept.path == tmp_path / "A (2).md"
    assert group.spelling_files == ["a.md", "A (2).md"]
    assert group.slot_collisions == {}


@pytest.mark.parametrize(
    ("plain", "copy_name", "lone_name"),
    [
        ("CAFÉ.md", "café (1).md", "cafe\u0301 (2).md"),
        ("Fußbälle (5).md", "FUSSBÄLLE (5) (1).md", "FUSSBA\u0308LLE (5).md"),
    ],
)
def test_grouping_folds_case_without_normalizing_unicode(
    tmp_path: Path, plain: str, copy_name: str, lone_name: str
) -> None:
    """Only the decomposed spelling stays lone, even when the plain file is numbered."""
    names = {plain, copy_name, lone_name}
    for name in names:
        _write(tmp_path / name)

    (group,), lone = copies.groups_in_folder(tmp_path, names)

    assert [copy.path.name for copy in group.all_copies] == [plain, copy_name]
    assert [path.name for path in lone] == [lone_name]


def test_scan_finds_a_plain_file_spelled_differently(tmp_path: Path) -> None:
    """The group takes the spelling of the plain file that exists."""
    _write(tmp_path / "Notes.md")
    _write(tmp_path / "notes (1).md")

    (group,) = scan_folder(tmp_path).groups

    assert group.plain_name == "Notes.md"
    assert sorted(group.copies) == [0, 1]


def test_scan_without_plain_file_uses_the_kept_copys_spelling(tmp_path: Path) -> None:
    """With no plain file, the plain name is the kept copy's name without its number."""
    _write(tmp_path / "x (1).md")
    _write(tmp_path / "X (2).md")

    (group,) = scan_folder(tmp_path).groups

    assert group.plain_name == "X.md"
    assert group.spelling_files == ["x (1).md", "X (2).md"]


def test_scan_groups_of_one_spelling_have_one_spelling(tmp_path: Path) -> None:
    """A group whose files share one spelling lists that spelling once."""
    _write(tmp_path / "a.md")
    _write(tmp_path / "a (1).md")

    (group,) = scan_folder(tmp_path).groups

    assert group.spelling_files == ["a.md"]


def test_scan_two_files_in_one_ladder_slot_are_recorded(tmp_path: Path) -> None:
    """Names that differ only in case but are separate files share a slot, which is recorded."""
    _write(tmp_path / "a.md")
    if (tmp_path / "A.md").exists():
        pytest.skip("this file system ignores case, so a.md and A.md cannot both exist")
    _write(tmp_path / "A.md")
    _write(tmp_path / "a (1).md")
    _write(tmp_path / "A (1).md")

    (group,) = scan_folder(tmp_path).groups

    assert group.slot_collisions == {0: ["A.md", "a.md"], 1: ["A (1).md", "a (1).md"]}
    assert sorted(group.copies) == [0, 1]


def test_scan_joins_both_spellings_of_a_compound_extension(tmp_path: Path) -> None:
    """`archive (1).tar.gz` and `archive.tar (2).gz` are copies of one archive."""
    _write(tmp_path / "archive.tar.gz")
    _write(tmp_path / "archive (1).tar.gz")
    _write(tmp_path / "archive.tar (2).gz")

    (group,) = scan_folder(tmp_path).groups

    assert group.plain_name == "archive.tar.gz"
    assert sorted(group.copies) == [0, 1, 2]
    assert group.kept.path == tmp_path / "archive.tar (2).gz"
    assert group.slot_collisions == {}


def test_scan_compound_extension_copies_without_plain_file(tmp_path: Path) -> None:
    """Copies before a compound extension form a group named like the plain archive."""
    _write(tmp_path / "archive (1).tar.gz")
    _write(tmp_path / "archive (2).tar.gz")

    (group,) = scan_folder(tmp_path).groups

    assert group.plain_name == "archive.tar.gz"
    assert sorted(group.copies) == [1, 2]


def test_scan_same_number_in_both_compound_spellings_shares_a_slot(tmp_path: Path) -> None:
    """Both spellings of copy 1 are recorded as two files for one slot."""
    _write(tmp_path / "archive.tar.gz")
    _write(tmp_path / "archive (1).tar.gz")
    _write(tmp_path / "archive.tar (1).gz")

    (group,) = scan_folder(tmp_path).groups

    assert group.slot_collisions == {1: ["archive (1).tar.gz", "archive.tar (1).gz"]}
    assert sorted(group.copies) == [0, 1]


def test_scan_reports_numbered_dirs(tmp_path: Path) -> None:
    """Numbered folders are reported, and files inside them are still scanned."""
    _write(tmp_path / "Folder" / "f.md")
    _write(tmp_path / "Folder (1)" / "f.md")
    _write(tmp_path / "Folder (1)" / "f (1).md")

    scan = scan_folder(tmp_path)

    assert scan.numbered_dirs == [tmp_path / "Folder (1)"]
    assert [g.relative_to(tmp_path) for g in scan.groups] == ["Folder (1)/f.md"]


def test_scan_reports_numbered_dirs_with_dots_in_their_names(tmp_path: Path) -> None:
    """A dot before " (N)" does not hide a numbered folder, and a dot alone does not make one."""
    for name in ["1. Projects (1)", "D.v1 (1)", "v1.2", "Report (final)", "1. Projects"]:
        (tmp_path / name).mkdir()

    scan = scan_folder(tmp_path)

    assert sorted(scan.numbered_dirs) == [tmp_path / "1. Projects (1)", tmp_path / "D.v1 (1)"]


def test_scan_skips_excluded_dirs(tmp_path: Path) -> None:
    """Excluded folder names hide their groups."""
    _write(tmp_path / ".git" / "x.md")
    _write(tmp_path / ".git" / "x (1).md")

    assert scan_folder(tmp_path, exclude_dirs=[".git"]).groups == []
    assert len(scan_folder(tmp_path).groups) == 1


def test_scan_skips_numbered_folder_links(tmp_path: Path) -> None:
    """A linked folder contributes neither its numbered name nor its files to the scan."""
    root = tmp_path / "root"
    root.mkdir()
    target = tmp_path / "outside"
    _write(target / "a.md")
    make_folder_link(root / "link (1)", target)

    scan = scan_folder(root)

    assert scan.numbered_dirs == []
    assert scan.files_scanned == 0


def test_scan_lists_each_folder_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A single listing supplies files and numbered folders, even one we cannot enter."""
    readable = tmp_path / "ok (1)"
    _write(readable / "a.md")
    _write(readable / "a (1).md")
    locked = tmp_path / "locked (2)"
    _write(locked / "b.md")
    _write(tmp_path / "Skip (3)" / "c.md")
    listings: list[Path] = []
    real_scandir = os.scandir

    def fake_scandir(path: str) -> object:
        """Refuse to list `locked`, list everything else for real.

        Args:
            path: Folder `os.walk` wants to list.

        Returns:
            object: The real `os.scandir` iterator for other folders.

        Raises:
            PermissionError: For the locked folder.
        """
        listings.append(Path(path))
        if Path(path) == locked:
            raise PermissionError(13, "Access is denied", path)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", fake_scandir)

    scan = scan_folder(tmp_path, exclude_dirs=["skip*"])

    assert sorted(listings) == [tmp_path, locked, readable]
    assert scan.files_scanned == 2
    assert [g.relative_to(tmp_path) for g in scan.groups] == ["ok (1)/a.md"]
    assert scan.numbered_dirs == [locked, readable]
    assert scan.unreadable_dirs == [locked]


def test_scan_requires_existing_folder(tmp_path: Path) -> None:
    """Scanning a folder that does not exist is an error, not an empty result."""
    with pytest.raises(NotADirectoryError):
        scan_folder(tmp_path / "missing")


def test_scan_is_deterministic(tmp_path: Path) -> None:
    """Scanning the same folder twice gives equal results."""
    for name in ["z.md", "z (1).md", "a.md", "a (1).md", "m (1).md", "m (2).md"]:
        _write(tmp_path / name)

    first = scan_folder(tmp_path)
    second = scan_folder(tmp_path)

    assert first == second
    assert [g.plain_name for g in first.groups] == ["a.md", "m.md", "z.md"]


def test_read_content_text_binary_bom_and_error(tmp_path: Path) -> None:
    """UTF-8 (with or without BOM) is text; other bytes are binary; unreadable gives an error."""
    text_file = _write(tmp_path / "t.md", "héllo\nwörld\n")
    bom_file = _write(tmp_path / "b.md", b"\xef\xbb\xbfabc")
    binary_file = _write(tmp_path / "p.pdf", b"%PDF\xff\xfe\x00\x01")

    text = read_content(text_file)
    bom = read_content(bom_file)
    binary = read_content(binary_file)
    missing = read_content(tmp_path / "missing.md")

    assert text.text == "héllo\nwörld\n"
    assert text.sha256 == hashlib.sha256(text_file.read_bytes()).hexdigest()
    assert text.error is None
    assert bom.text == "abc"
    assert binary.text is None
    assert binary.sha256 == hashlib.sha256(b"%PDF\xff\xfe\x00\x01").hexdigest()
    assert missing.sha256 is None
    assert missing.text is None
    assert missing.error is not None


def test_read_content_nul_bytes_are_binary(tmp_path: Path) -> None:
    """A file with a NUL byte is binary even when every byte is valid UTF-8."""
    blob = _write(tmp_path / "blob.bin", bytes(16))
    mixed = _write(tmp_path / "mixed.txt", b"readable line\n\x00 then more\n")

    assert read_content(blob).text is None
    assert read_content(blob).sha256 == hashlib.sha256(bytes(16)).hexdigest()
    assert read_content(mixed).text is None


def test_read_content_other_control_characters_stay_text(tmp_path: Path) -> None:
    """A BOM, tabs, CR LF and form feeds do not make a UTF-8 file binary."""
    path = _write(tmp_path / "t.txt", b"\xef\xbb\xbfa\tb\r\nc\x0c\n")

    content = read_content(path)

    assert content.text == "a\tb\r\nc\x0c\n"
    assert len(content.text) == 8


def test_read_content_large_file_hashes_without_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Files above the text-size limit are hashed but not decoded."""
    monkeypatch.setattr(copies, "TEXT_SIZE_LIMIT", 4)
    big = _write(tmp_path / "big.md", "0123456789")

    content = read_content(big)

    assert content.text is None
    assert content.sha256 == hashlib.sha256(b"0123456789").hexdigest()


def test_read_content_names_the_kind_of_each_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Text, binary, empty and too large files each get their own kind; an unread file has none."""
    monkeypatch.setattr(copies, "TEXT_SIZE_LIMIT", 10)
    big = read_content(_write(tmp_path / "big.md", "0123456789ab"))

    assert read_content(_write(tmp_path / "t.md", "héllo")).kind == "text"
    assert read_content(_write(tmp_path / "p.pdf", b"%PDF\xff\xfe")).kind == "binary"
    assert read_content(_write(tmp_path / "n.bin", bytes(4))).kind == "binary"
    assert read_content(_write(tmp_path / "e.md", b"")).kind == "empty"
    assert big.kind == "too large"
    assert big.text is None
    assert big.sha256 == hashlib.sha256(b"0123456789ab").hexdigest()
    assert read_content(tmp_path / "missing.md").kind is None


def test_read_content_flags_a_file_that_differs_from_the_scan(tmp_path: Path) -> None:
    """A size or time other than the scanned one means the file changed during the check."""
    path = _write(tmp_path / "t.md", "four")
    stat = path.stat()
    same = read_content(path, scanned_size=stat.st_size, scanned_mtime_ns=stat.st_mtime_ns)
    other_size = read_content(
        path, scanned_size=stat.st_size + 1, scanned_mtime_ns=stat.st_mtime_ns
    )
    other_time = read_content(
        path, scanned_size=stat.st_size, scanned_mtime_ns=stat.st_mtime_ns + 1
    )

    assert not same.changed_during_check
    assert same.text == "four"
    assert not read_content(path).changed_during_check  # callers without a scan are unaffected
    for changed in (other_size, other_time):
        assert changed.changed_during_check
        assert (changed.sha256, changed.text, changed.kind, changed.error) == (None,) * 4


def test_read_content_flags_a_file_that_changes_during_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file saved again while it is read is reported, not hashed as if it were stable."""
    path = _write(tmp_path / "t.md", "first version\n")
    stat = path.stat()
    real_fstat = os.fstat
    looks: list[int] = []

    def fstat_then_save(fd: int) -> os.stat_result:
        """Stat an open file, saving a new version first on every look after the first.

        Args:
            fd: File descriptor of the file being read.

        Returns:
            os.stat_result: What `os.fstat` returns for `fd`.
        """
        if looks:
            _write(path, "second version, saved while the first was being read\n")
        looks.append(fd)
        return real_fstat(fd)

    monkeypatch.setattr(os, "fstat", fstat_then_save)

    content = read_content(path, scanned_size=stat.st_size, scanned_mtime_ns=stat.st_mtime_ns)

    assert content.changed_during_check
    assert content.sha256 is None


def _write(path: Path, content: str | bytes = "x") -> Path:
    """Create `path` (and its parents) with the given content.

    Args:
        path: File to create.
        content: Text (written as UTF-8 with line endings kept as given) or raw bytes.

    Returns:
        Path: The created file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8", newline="")
    return path
